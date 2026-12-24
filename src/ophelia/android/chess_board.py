"""Chess on the phone: find the board in a screenshot, follow the game, play
moves with exact taps.

Playing by sight went badly (Dec 21): every move took a screenshot, a vision
read that confused pieces ("board's a real mess of readings"), a guessed tap,
another screenshot to check, and she ran out of tool rounds twice placing a
handful of moves. Chess doesn't need any of that:

- The board is an 8x8 grid of two alternating colours, so its exact corners
  come straight out of the pixels. Each square is then either empty, a light
  piece or a dark piece, read the same way.
- The game itself is tracked with python-chess from the start position (or a
  FEN). Whatever changed on screen is matched against the legal moves, so
  the opponent's reply is known exactly, without guessing piece shapes.
- A move is two taps on square centres computed from the corners, then a
  fresh read to confirm the piece actually moved (a drag as the fallback).

Works for chess.com, lichess and most apps that draw a plain two-colour
board, either way up.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Loaded with every tool at startup, so a missing package here must only cost
# her chess: on Dec 24 numpy was gone from the phone and she couldn't start.
try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]
try:
    import chess
except ImportError:
    chess = None  # type: ignore[assignment]


def missing_packages() -> list[str]:
    return [name for name, mod in (("numpy", np), ("chess", chess)) if mod is None]

FILES = "abcdefgh"
_TOL = 26  # colour distance that still counts as a board colour
_OFF = 25  # pixel this far from its square's colour is part of a piece
_PIECE_DIST = 70  # a piece's outline is at least this far off
_OCCUPIED = 0.15  # share of a square's middle that must be piece pixels
_MIN_SCORE = 0.85  # share of squares that must follow the checker pattern

Colours = dict[str, str]  # square name -> "w" | "b" (empty squares absent)


@dataclass
class Board:
    """Where the board is on screen, in screenshot pixels."""

    left: float
    top: float
    size: float  # one square
    white_bottom: bool = True
    colours: tuple = ()  # the two square colours, to re-find it quickly

    def square_box(self, row: int, col: int) -> tuple[int, int, int, int]:
        """Pixel box of the square at screen row/col (0,0 = top left)."""
        x1 = self.left + col * self.size
        y1 = self.top + row * self.size
        return (round(x1), round(y1), round(x1 + self.size), round(y1 + self.size))

    def screen_cell(self, square: str) -> tuple[int, int]:
        f, r = FILES.index(square[0]), int(square[1]) - 1
        if self.white_bottom:
            return 7 - r, f
        return r, 7 - f

    def square_at(self, row: int, col: int) -> str:
        if self.white_bottom:
            return f"{FILES[col]}{8 - row}"
        return f"{FILES[7 - col]}{row + 1}"

    def center(self, square: str, scale: tuple[float, float] = (1.0, 1.0)) -> tuple[int, int]:
        row, col = self.screen_cell(square)
        x = (self.left + (col + 0.5) * self.size) * scale[0]
        y = (self.top + (row + 0.5) * self.size) * scale[1]
        return round(x), round(y)


def _load(image: Any) -> np.ndarray:
    if isinstance(image, np.ndarray):
        return image[..., :3].astype(np.int16)
    from PIL import Image

    with Image.open(image) as im:
        return np.asarray(im.convert("RGB")).astype(np.int16)


def _near(img: np.ndarray, colour: np.ndarray, tol: int = _TOL) -> np.ndarray:
    return np.abs(img - colour).max(axis=2) <= tol


def _longest_run(flags: np.ndarray) -> tuple[int, int]:
    best, start, cur = (0, 0), None, 0
    for i, f in enumerate(list(flags) + [False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    return best


def _checker_score(img: np.ndarray, left: int, top: int, size: float,
                   c1: np.ndarray, c2: np.ndarray) -> float:
    m1, m2 = _near(img, c1), _near(img, c2)
    agree = 0
    for row in range(8):
        for col in range(8):
            y1, x1 = int(top + row * size), int(left + col * size)
            y2, x2 = int(top + (row + 1) * size), int(left + (col + 1) * size)
            a, b = m1[y1:y2, x1:x2].mean(), m2[y1:y2, x1:x2].mean()
            if max(a, b) < 0.15:
                continue  # highlighted or covered: no vote
            agree += 1 if (a > b) == ((row + col) % 2 == 0) else -1
    return abs(agree) / 64


def find_board(image: Any, hint: Board | None = None) -> Board | None:
    """The board's square grid in a screenshot, or None if there isn't one.
    `hint` (the last board found) is checked first: boards don't move."""
    full = _load(image)
    step = max(1, min(full.shape[:2]) // 400)
    img = full[::step, ::step]
    if hint is not None and hint.colours:
        c1, c2 = (np.array(c, dtype=np.int16) for c in hint.colours)
        if _checker_score(img, round(hint.left / step), round(hint.top / step),
                          hint.size / step, c1, c2) >= _MIN_SCORE:
            return Board(hint.left, hint.top, hint.size, colours=hint.colours)
    h, w = img.shape[:2]
    quant = (img // 16).reshape(-1, 3)
    keys, counts = np.unique(quant[:, 0] * 256 + quant[:, 1] * 16 + quant[:, 2],
                             return_counts=True)
    top_bins = keys[np.argsort(counts)[::-1][:8]]
    colours = []
    for k in top_bins:
        q = np.array([k // 256, (k // 16) % 16, k % 16])
        sel = (quant == q).all(axis=1)
        colours.append(img.reshape(-1, 3)[sel].mean(axis=0).round().astype(np.int16))
    best: tuple[float, Board] | None = None
    for c1, c2 in itertools.combinations(colours, 2):
        if np.abs(c1 - c2).max() <= 2 * _TOL:
            continue
        mask = _near(img, c1) | _near(img, c2)
        r1, r2 = _longest_run(mask.mean(axis=1) >= 0.2)
        if r2 - r1 < h * 0.15:
            continue
        cols = mask[r1:r2].mean(axis=0) >= 0.2
        x1, x2 = _longest_run(cols)
        bw, bh = x2 - x1, r2 - r1
        if not bw or abs(bw - bh) > 0.06 * max(bw, bh):
            continue
        side = (bw + bh) / 2
        score = _checker_score(img, x1, r1, side / 8, c1, c2)
        if score >= _MIN_SCORE and (best is None or score > best[0]):
            best = (score, Board(left=x1 * step, top=r1 * step, size=side * step / 8,
                                 colours=(tuple(int(v) for v in c1),
                                          tuple(int(v) for v in c2))))
    if best is None:
        return None
    return best[1]


def read_squares(image: Any, board: Board) -> dict[tuple[int, int], str]:
    """(row, col) on screen -> "w" or "b" for every square holding a piece."""
    img = _load(image)
    out: dict[tuple[int, int], str] = {}
    for row in range(8):
        for col in range(8):
            x1, y1, x2, y2 = board.square_box(row, col)
            sq = img[y1:y2, x1:x2]
            if sq.size == 0:
                continue
            s = sq.shape[0]
            e1, e2 = max(1, int(s * 0.03)), max(2, int(s * 0.10))
            ring = np.concatenate([
                sq[e1:e2, e1:-e1].reshape(-1, 3), sq[-e2:-e1, e1:-e1].reshape(-1, 3),
                sq[e1:-e1, e1:e2].reshape(-1, 3), sq[e1:-e1, -e2:-e1].reshape(-1, 3),
            ])
            bg = np.median(ring, axis=0)
            m = int(s * 0.18)
            mid = sq[m:s - m, m:s - m].reshape(-1, 3)
            dist = np.abs(mid - bg).max(axis=1)
            # A light piece on a light square differs only a little in its
            # body, so the piece is everything off the square's colour; its
            # outline must still stand out, which move-hint dots don't.
            off = dist > _OFF
            if off.mean() < _OCCUPIED or (dist > _PIECE_DIST).mean() < 0.01:
                continue
            px = mid[off]
            lum = (0.299 * px[:, 0] + 0.587 * px[:, 1] + 0.114 * px[:, 2])
            out[(row, col)] = "w" if np.median(lum) >= 140 else "b"
    return out


def orient(board: Board, cells: dict[tuple[int, int], str]) -> None:
    """Set which side sits at the bottom from where the light pieces are."""
    score = sum((1 if v == "w" else -1) * (1 if row >= 4 else -1)
                for (row, _), v in cells.items())
    board.white_bottom = score >= 0


def to_colours(board: Board, cells: dict[tuple[int, int], str]) -> Colours:
    return {board.square_at(r, c): v for (r, c), v in cells.items()}


def colours_of(position: "chess.Board") -> Colours:
    return {chess.square_name(sq): ("w" if p.color else "b")
            for sq, p in position.piece_map().items()}


def _mismatch(a: Colours, b: Colours) -> int:
    return sum(1 for sq in set(a) | set(b) if a.get(sq) != b.get(sq))


def _masks(seen: Colours) -> tuple[int, int]:
    w = b = 0
    for sq, v in seen.items():
        bit = 1 << chess.parse_square(sq)
        if v == "w":
            w |= bit
        else:
            b |= bit
    return w, b


def _off_by(pos: "chess.Board", w: int, b: int) -> int:
    """Squares whose colour differs from what's on screen."""
    return bin((pos.occupied_co[chess.WHITE] ^ w) | (pos.occupied_co[chess.BLACK] ^ b)).count("1")


def find_moves(position: "chess.Board", seen: Colours, depth: int = 3) -> list | None:
    """The moves (up to `depth` plies) that turn `position` into what's on
    screen: [] if nothing changed, None if no line matches."""
    w, b = _masks(seen)
    if _off_by(position, w, b) == 0:
        return []
    frontier: list[tuple["chess.Board", list]] = [(position, [])]
    for ply in range(depth):
        left = depth - ply - 1
        nxt = []
        for pos, line in frontier:
            for mv in pos.legal_moves:
                if mv.promotion not in (None, chess.QUEEN):
                    continue
                pos.push(mv)
                off = _off_by(pos, w, b)
                if off == 0:
                    pos.pop()
                    return line + [mv]
                # one ply changes at most 4 squares (castling)
                if off <= 4 * left:
                    nxt.append((pos.copy(stack=False), line + [mv]))
                pos.pop()
        frontier = nxt
    return None


def ascii_board(position: "chess.Board", white_bottom: bool) -> str:
    rows = str(position).splitlines()
    if not white_bottom:
        rows = [" ".join(reversed(r.split(" "))) for r in reversed(rows)]
    ranks = range(8, 0, -1) if white_bottom else range(1, 9)
    files = FILES if white_bottom else FILES[::-1]
    body = [f"{n} {r}" for n, r in zip(ranks, rows)]
    return "\n".join(body + ["  " + " ".join(files)])


@dataclass
class Game:
    """The game she's following, saved between turns."""

    start_fen: str = ""
    moves: list[str] = field(default_factory=list)  # UCI
    me: str = ""  # "w" | "b"
    white_bottom: bool | None = None

    def position(self) -> "chess.Board":
        pos = chess.Board(self.start_fen or chess.STARTING_FEN)
        for m in self.moves:
            pos.push_uci(m)
        return pos

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.__dict__))

    @classmethod
    def load(cls, path: Path) -> "Game | None":
        try:
            data = json.loads(path.read_text())
            game = cls(**data)
            game.position()
            return game
        except Exception:
            return None


def describe(game: Game, white_bottom: bool, new_moves: list[str] | None = None) -> str:
    pos = game.position()
    lines = []
    if new_moves:
        lines.append("New on the board: " + ", ".join(new_moves) + ".")
    lines.append(ascii_board(pos, white_bottom))
    lines.append("(capitals = white, lowercase = black)")
    if pos.is_game_over():
        out = pos.outcome()
        why = out.termination.name.lower().replace("_", " ") if out else "over"
        winner = {True: "White", False: "Black", None: "Nobody"}[out.winner if out else None]
        lines.append(f"Game over: {why}. {winner} wins." if winner != "Nobody"
                     else f"Game over: {why}, a draw.")
        return "\n".join(lines)
    side = "white" if pos.turn else "black"
    mine = game.me and (("w" if pos.turn else "b") == game.me)
    turn = f"{side} to move" + (" (you)" if mine else " (opponent)" if game.me else "")
    if pos.is_check():
        turn += ", in check"
    lines.append(turn.capitalize() + ".")
    if mine or not game.me:
        legal = sorted(pos.san(m) for m in pos.legal_moves)
        lines.append("Legal moves: " + " ".join(legal))
    return "\n".join(lines)
