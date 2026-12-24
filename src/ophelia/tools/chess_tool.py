"""phone_chess: play chess on the phone by reading the board's pixels and
tapping exact squares (android/chess_board.py has the why)."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import structlog

from ophelia.android import chess_board as cb

log = structlog.get_logger()

_SETTLE_S = 1.2  # piece animation after a tap
_POLL_S = 2.5


class ChessToolMixin:
    def _chess_path(self) -> Path:
        return Path(self.settings.data_dir) / "chess_game.json"

    async def _chess_read(self) -> tuple[cb.Board, dict, tuple[float, float]] | str:
        """Screenshot -> (board, squares by screen cell, screen->tap scale)."""
        shot = Path(self.settings.data_dir) / "screenshots" / "chess_now.png"
        await self.android.screenshot_path(shot)
        if not shot.is_file():
            return "Couldn't take a screenshot of the phone."
        try:
            board = await asyncio.to_thread(cb.find_board, shot,
                                            getattr(self, "_chess_board_hint", None))
            self._chess_board_hint = board
            if board is None:
                return ("I can't find a chess board on screen. Open the game so the "
                        "board is fully visible (not a menu or a review screen).")
            cells = await asyncio.to_thread(cb.read_squares, shot, board)
            from PIL import Image

            with Image.open(shot) as im:
                sw, sh = im.size
        finally:
            shot.unlink(missing_ok=True)
        scale = (1.0, 1.0)
        try:
            native = await self.android.display_size()
            if native and (native[0], native[1]) != (sw, sh):
                scale = (native[0] / sw, native[1] / sh)
        except Exception:
            pass
        return board, cells, scale

    def _chess_sync(self, game: cb.Game, board: cb.Board, cells: dict) -> list | None:
        """Moves since the last look; also settles which way up the board is."""
        pos = game.position()
        options = [game.white_bottom] if game.white_bottom is not None else [True, False]
        for wb in options:
            board.white_bottom = wb
            line = cb.find_moves(pos, cb.to_colours(board, cells))
            if line is not None:
                game.white_bottom = wb
                return line
        if game.white_bottom is not None:
            board.white_bottom = game.white_bottom
        return None

    async def _chess_follow(self, game: cb.Game, tries: int = 2):
        """Read the screen and bring the game up to date. Returns
        (board, scale, new SAN moves) or an error string."""
        last = ""
        for attempt in range(tries):
            if attempt:
                await asyncio.sleep(_SETTLE_S)
            got = await self._chess_read()
            if isinstance(got, str):
                return got
            board, cells, scale = got
            line = self._chess_sync(game, board, cells)
            if line is not None:
                pos = game.position()
                sans = []
                for mv in line:
                    sans.append(pos.san(mv))
                    pos.push(mv)
                    game.moves.append(mv.uci())
                game.save(self._chess_path())
                return board, scale, sans
            seen = cb.to_colours(board, cells)
            want = cb.colours_of(game.position())
            diff = sorted(sq for sq in set(seen) | set(want) if seen.get(sq) != want.get(sq))
            last = ", ".join(diff[:12])
        return ("The board on screen doesn't follow from the game I'm tracking "
                f"(squares that differ: {last}). If a new game started, use "
                "action=new; if you joined mid-game, action=setup with the position "
                "as a FEN.")

    async def _phone_chess(self, action: str = "look", move: str = "", color: str = "",
                           fen: str = "", wait: float = 20) -> str:
        reason = self._phone_unavailable_reason()
        if reason:
            return reason
        missing = cb.missing_packages()
        if missing:
            return (f"Chess needs packages that aren't installed: {', '.join(missing)}. "
                    f"In Termux: {sys.executable} -m pip install {' '.join(missing)}, "
                    "then restart.")
        action = (action or "look").strip().lower()
        side = {"white": "w", "w": "w", "black": "b", "b": "b"}.get((color or "").lower(), "")
        path = self._chess_path()

        if action in ("new", "setup"):
            start = ""
            if action == "setup":
                try:
                    start = cb.chess.Board(fen).fen()
                except Exception:
                    return f"That FEN doesn't parse: {fen!r}"
            got = await self._chess_read()
            if isinstance(got, str):
                return got
            board, cells, _ = got
            cb.orient(board, cells)
            game = cb.Game(start_fen=start, me=side or ("w" if board.white_bottom else "b"),
                           white_bottom=board.white_bottom)
            line = cb.find_moves(game.position(), cb.to_colours(board, cells), depth=2)
            if line is None:
                return ("The board on screen isn't the " + ("position in that FEN"
                        if start else "starting position") + " (or a move or two after "
                        "it). Wait for the new game to appear, or give the current "
                        "position with action=setup fen=...")
            game.moves = [m.uci() for m in line]
            game.save(path)
            return (f"Following a new game, you play {'white' if game.me == 'w' else 'black'}.\n"
                    + cb.describe(game, board.white_bottom))

        game = cb.Game.load(path)
        if game is None:
            return ("I'm not following a game yet. At the start of a game: "
                    "phone_chess action=new (color=white|black if it can't tell). "
                    "Mid-game: action=setup fen=\"...\".")

        if action == "look":
            got = await self._chess_follow(game)
            if isinstance(got, str):
                return got
            board, _, sans = got
            return cb.describe(game, board.white_bottom, sans)

        if action == "wait":
            return await self._chess_wait(game, wait)

        if action != "move":
            return "action must be look, move, wait, new or setup."
        got = await self._chess_follow(game)
        if isinstance(got, str):
            return got
        board, scale, sans = got
        pos = game.position()
        if pos.is_game_over():
            return cb.describe(game, board.white_bottom, sans)
        if game.me and ("w" if pos.turn else "b") != game.me:
            return ("It's the opponent's turn; nothing played. "
                    + await self._chess_wait(game, wait))
        try:
            mv = pos.parse_san(move.strip())
        except Exception:
            try:
                mv = cb.chess.Move.from_uci(move.strip().lower())
                if mv not in pos.legal_moves:
                    raise ValueError
            except Exception:
                legal = " ".join(sorted(pos.san(m) for m in pos.legal_moves))
                return f"{move!r} isn't a legal move here. Legal moves: {legal}"
        san = pos.san(mv)
        frm, to = cb.chess.square_name(mv.from_square), cb.chess.square_name(mv.to_square)
        after = pos.copy(stack=False)
        after.push(mv)
        played = False
        for how in ("tap", "drag"):
            await self._chess_touch(board, scale, frm, to, how, mv.promotion)
            await asyncio.sleep(_SETTLE_S)
            got = await self._chess_read()
            if isinstance(got, str):
                return got
            b2, cells, _ = got
            b2.white_bottom = board.white_bottom
            seen = cb.to_colours(b2, cells)
            reply = cb.find_moves(after, seen, depth=1)  # her move, maybe a fast reply
            if reply is not None:
                played = True
                line = [mv] + reply
                game.moves.extend(m.uci() for m in line)
                break
            if seen == cb.colours_of(pos):
                continue  # nothing happened: try a drag
            break
        game.save(path)
        log.info("chess.move", move=san, played=played)
        if not played:
            return (f"Tried {san} ({frm} to {to}) but the board didn't change to it. "
                    "Something may be covering the board (a popup, a review screen). "
                    "Look with phone_see_screen, then phone_chess action=look.")
        msg = f"Played {san}."
        if len(line) > 1:
            replies = []
            p = pos.copy(stack=False)
            for m in line:
                replies.append(p.san(m))
                p.push(m)
            msg += " Opponent answered " + ", ".join(replies[1:]) + "."
            return msg + "\n" + cb.describe(game, board.white_bottom)
        if game.position().is_game_over() or wait <= 0:
            return msg + "\n" + cb.describe(game, board.white_bottom)
        return msg + " " + await self._chess_wait(game, wait)

    async def _chess_touch(self, board: cb.Board, scale, frm: str, to: str, how: str,
                           promotion) -> None:
        x1, y1 = board.center(frm, scale)
        x2, y2 = board.center(to, scale)
        if how == "drag":
            await self.android.swipe(x1, y1, x2, y2, 350)
        else:
            await self.android.tap(x1, y1)
            await asyncio.sleep(0.35)
            await self.android.tap(x2, y2)
        if promotion:
            # Apps list queen, knight, rook, bishop from the target square
            # towards the middle of the board.
            await asyncio.sleep(0.8)
            k = {cb.chess.QUEEN: 0, cb.chess.KNIGHT: 1, cb.chess.ROOK: 2,
                 cb.chess.BISHOP: 3}.get(promotion, 0)
            row, _ = board.screen_cell(to)
            dy = (k if row == 0 else -k) * board.size * scale[1]
            await self.android.tap(x2, round(y2 + dy))

    async def _chess_wait(self, game: cb.Game, wait: float) -> str:
        """Watch until the opponent moves (or `wait` seconds pass)."""
        deadline = time.time() + max(0.0, min(float(wait or 0), 120.0))
        while True:
            got = await self._chess_follow(game, tries=1)
            if isinstance(got, str):
                if time.time() >= deadline:
                    return got
            else:
                board, _, sans = got
                pos = game.position()
                mine = game.me and ("w" if pos.turn else "b") == game.me
                if sans or mine or pos.is_game_over() or time.time() >= deadline:
                    head = "" if (sans or mine or pos.is_game_over()) else (
                        "Opponent hasn't moved yet. ")
                    return head + cb.describe(game, board.white_bottom, sans)
            await asyncio.sleep(_POLL_S)
