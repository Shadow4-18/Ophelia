"""phone_chess: board found from pixels, game followed, moves tapped exactly."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import chess
import pytest
from PIL import Image, ImageDraw

from ophelia.android import chess_board as cb
from ophelia.tools import chess_tool
from ophelia.tools.chess_tool import ChessToolMixin

W, H = 1080, 2400
LEFT, TOP, SQ = 0, 620, 135
LIGHT, DARK = (235, 236, 208), (119, 149, 86)
THEMES = {
    "chesscom": (LIGHT, DARK, (49, 46, 43)),
    "lichess": ((240, 217, 181), (181, 136, 99), (22, 21, 18)),
}


def render(position: chess.Board, white_bottom: bool = True, *, theme="chesscom",
           highlight=(), left=LEFT, top=TOP, sq=SQ) -> Image.Image:
    light, dark, bg = THEMES[theme]
    im = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 160], fill=(30, 30, 30))
    d.text((40, 300), "Opponent (1500)", fill=(220, 220, 220))
    geo = cb.Board(left=left, top=top, size=sq, white_bottom=white_bottom)
    for row in range(8):
        for col in range(8):
            x1, y1, x2, y2 = geo.square_box(row, col)
            name = geo.square_at(row, col)
            fill = light if (row + col) % 2 == 0 else dark
            if name in highlight:
                fill = (246, 246, 105) if fill == light else (186, 202, 43)
            d.rectangle([x1, y1, x2 - 1, y2 - 1], fill=fill)
            if col == 0:  # rank number in the corner, like chess.com
                d.text((x1 + 4, y1 + 4), name[1], fill=dark if fill == light else light)
            piece = position.piece_at(chess.parse_square(name))
            if piece:
                m = sq * 0.2
                body = (248, 248, 248) if piece.color else (86, 83, 82)
                line = (60, 60, 60) if piece.color else (200, 200, 200)
                d.ellipse([x1 + m, y1 + m, x2 - m, y2 - m], fill=body, outline=line, width=4)
                d.text(((x1 + x2) / 2 - 4, (y1 + y2) / 2 - 6), piece.symbol(), fill=line)
    return im


def test_finds_board_both_themes(tmp_path):
    for theme in THEMES:
        path = tmp_path / f"{theme}.png"
        render(chess.Board(), theme=theme).save(path)
        b = cb.find_board(path)
        assert b is not None, theme
        assert abs(b.left - LEFT) <= 4 and abs(b.top - TOP) <= 4
        assert abs(b.size - SQ) <= 1.5


def test_finds_inset_board(tmp_path):
    path = tmp_path / "s.png"
    render(chess.Board(), left=40, top=700, sq=125).save(path)
    b = cb.find_board(path)
    assert abs(b.left - 40) <= 4 and abs(b.top - 700) <= 4 and abs(b.size - 125) <= 1.5


def test_no_board(tmp_path):
    path = tmp_path / "menu.png"
    Image.new("RGB", (W, H), (40, 40, 40)).save(path)
    assert cb.find_board(path) is None


@pytest.mark.parametrize("white_bottom", [True, False])
def test_reads_pieces_and_orientation(tmp_path, white_bottom):
    pos = chess.Board()
    for san in ["e4", "c5", "Nf3", "Nc6", "Bc4", "e6"]:
        pos.push_san(san)
    path = tmp_path / "s.png"
    render(pos, white_bottom, highlight=("e7", "e6")).save(path)
    b = cb.find_board(path)
    cells = cb.read_squares(path, b)
    cb.orient(b, cells)
    assert b.white_bottom is white_bottom
    assert cb.to_colours(b, cells) == cb.colours_of(pos)


def test_find_moves_recovers_missed_plies():
    pos = chess.Board()
    later = pos.copy()
    for san in ["e4", "e5", "Nf3"]:
        later.push_san(san)
    line = cb.find_moves(pos, cb.colours_of(later))
    assert sorted(m.uci() for m in line) == ["e2e4", "e7e5", "g1f3"]
    assert cb.find_moves(pos, cb.colours_of(pos)) == []
    junk = dict(cb.colours_of(pos))
    junk.pop("a1"); junk.pop("h8")
    assert cb.find_moves(pos, junk, depth=2) is None


def test_castling_and_capture_found():
    pos = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    after = pos.copy(); after.push_san("O-O")
    assert pos.san(cb.find_moves(pos, cb.colours_of(after))[0]) == "O-O"
    pos = chess.Board("4k3/8/8/3p4/4P3/8/8/4K3 w - - 0 1")
    after = pos.copy(); after.push_san("exd5")
    assert cb.find_moves(pos, cb.colours_of(after))[0].uci() == "e4d5"


class FakePhone:
    """A chess app: a tap selects, a second tap moves; the bot replies at once."""

    mode = "shizuku"

    def __init__(self, white_bottom=True, me_white=True, broken_taps=False):
        self.pos = chess.Board()
        self.white_bottom = white_bottom
        self.geo = cb.Board(LEFT, TOP, SQ, white_bottom)
        self.selected = None
        self.taps: list[tuple[int, int]] = []
        self.broken_taps = broken_taps
        self.me_white = me_white
        self.last = ()

    def _square(self, x, y):
        return self.geo.square_at(int((y - TOP) // SQ), int((x - LEFT) // SQ))

    def _bot(self):
        if self.pos.turn != self.me_white and not self.pos.is_game_over():
            mv = sorted(self.pos.legal_moves, key=lambda m: m.uci())[0]
            self.pos.push(mv)
            self.last = (chess.square_name(mv.from_square), chess.square_name(mv.to_square))

    def _try(self, frm, to):
        mv = chess.Move.from_uci(frm + to)
        if mv in self.pos.legal_moves:
            self.pos.push(mv)
            self._bot()

    async def tap(self, x, y):
        self.taps.append((x, y))
        if self.broken_taps:
            return "ok"
        sq = self._square(x, y)
        if self.selected:
            self._try(self.selected, sq)
            self.selected = None
        else:
            self.selected = sq
        return "ok"

    async def swipe(self, x1, y1, x2, y2, ms=300):
        self._try(self._square(x1, y1), self._square(x2, y2))
        return "ok"

    async def screenshot_path(self, dest: Path):
        dest.parent.mkdir(parents=True, exist_ok=True)
        render(self.pos, self.white_bottom, highlight=self.last).save(dest)
        return str(dest)

    async def display_size(self):
        return (W, H)


class Tools(ChessToolMixin):
    def __init__(self, phone, tmp_path):
        self.android = phone
        self.settings = SimpleNamespace(data_dir=tmp_path)

    def _phone_unavailable_reason(self):
        return None


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(chess_tool, "_SETTLE_S", 0)
    monkeypatch.setattr(chess_tool, "_POLL_S", 0)


def test_play_a_game_as_white(tmp_path):
    phone = FakePhone()
    t = Tools(phone, tmp_path)
    out = asyncio.run(t._phone_chess("new"))
    assert "you play white" in out and "Legal moves:" in out
    out = asyncio.run(t._phone_chess("move", move="e4"))
    assert out.startswith("Played e4. Opponent answered")
    assert phone.taps[0] == cb.Board(LEFT, TOP, SQ).center("e2")
    out = asyncio.run(t._phone_chess("move", move="g1f3"))
    assert "Played Nf3" in out
    assert len(cb.Game.load(tmp_path / "chess_game.json").moves) == 4
    assert cb.Game.load(tmp_path / "chess_game.json").position() == phone.pos


def test_play_as_black_flipped(tmp_path):
    phone = FakePhone(white_bottom=False, me_white=False)
    t = Tools(phone, tmp_path)
    phone._bot()  # white (the bot) opens before she starts following
    out = asyncio.run(t._phone_chess("new"))
    assert "you play black" in out
    out = asyncio.run(t._phone_chess("move", move="e5"))
    assert "Played e5" in out
    assert cb.Game.load(tmp_path / "chess_game.json").position() == phone.pos


def test_drag_when_taps_dont_take(tmp_path):
    phone = FakePhone(broken_taps=True)
    t = Tools(phone, tmp_path)
    asyncio.run(t._phone_chess("new"))
    out = asyncio.run(t._phone_chess("move", move="d4"))
    assert "Played d4" in out


def test_illegal_move_lists_legal(tmp_path):
    t = Tools(FakePhone(), tmp_path)
    asyncio.run(t._phone_chess("new"))
    out = asyncio.run(t._phone_chess("move", move="Ke2"))
    assert "isn't a legal move" in out and "Nf3" in out


def test_opponent_move_seen_on_look(tmp_path):
    phone = FakePhone(me_white=False)
    t = Tools(phone, tmp_path)
    asyncio.run(t._phone_chess("new", color="black"))
    phone.pos.push_san("e4")
    out = asyncio.run(t._phone_chess("look"))
    assert "New on the board: e4" in out and "(you)" in out


def test_setup_from_fen(tmp_path):
    phone = FakePhone()
    for san in ["e4", "c5", "Nf3", "Nc6"]:
        phone.pos.push_san(san)
    t = Tools(phone, tmp_path)
    out = asyncio.run(t._phone_chess("new"))
    assert "isn't the starting position" in out
    out = asyncio.run(t._phone_chess("setup", fen=phone.pos.fen(), color="white"))
    assert "Following a new game" in out


def test_tool_registered():
    from ophelia.tools.android_tools import ANDROID_TOOL_DEFINITIONS

    assert any(d["function"]["name"] == "phone_chess" for d in ANDROID_TOOL_DEFINITIONS)
