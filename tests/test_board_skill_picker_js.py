"""Board skill picker: one shared dropdown, used by tickets and by groups.

Three bugs shaped this component, and each assertion below pins one of them:

  * The original `<input list="...">` + `change` pairing. Firefox silently
    suppresses a datalist when the input carries `autocomplete="off"`
    (settings.js already abandoned datalists for this), and `change` on a text
    input only fires once the field is committed — i.e. on blur. Clicking a
    suggestion therefore appeared to do nothing until you clicked somewhere
    else, which is exactly what users hit.
  * `_reloadDetail()` skips the re-render when `_detailSignature()` is
    unchanged, and the signature ignored `skills` — so an attached chip only
    appeared after the dialog was closed and reopened.
  * Group defaults were reachable only through a ticket's scope select, so
    managing a group's skills meant opening some ticket that happened to be in
    it. They now have their own popup off the board's "Groups" button.

These are static source assertions (no node in the test image), pinning the
shape of the fix rather than its runtime behaviour.
"""
import re
from pathlib import Path

import pytest

_BOARD = Path(__file__).resolve().parent.parent / "static" / "js" / "board.js"
_SRC = _BOARD.read_text(encoding="utf-8")


def _slice(start: str, end: str) -> str:
    return _SRC[_SRC.index(start) : _SRC.index(end)]


# The shared picker component, and the two dialogs that mount it.
_PICKER = _slice("function _mountSkillPicker(", "async function _refreshSkillViews(")
_TICKET_WIRING = _slice("// Skills: the shared picker", "#bd-delete")
# Ends at _openGroupManager, not at _fmtTok: the manager was added between the
# two, so the old end-marker quietly swallowed it and these assertions would
# have passed on manager code that never touched the skills dialog.
_GROUP_DIALOG = _slice("function _openGroupSkillsDialog(", "function _openGroupManager(")
_GROUP_MANAGER = _slice("function _openGroupManager(", "function _fmtTok(")
_SIGNATURE = _slice("function _detailSignature(", "function _pipelineState(")


def test_injected_css_literal_is_not_truncated():
    """A stray backtick inside the CSS block ends the template literal early.

    board.js injects its stylesheet as one big template literal, and that
    literal contains prose comments. A backtick in one of them (say around a
    CSS property name) closes the string mid-CSS: the rest of the block parses
    as code, the module is a SyntaxError, and since app.js imports board.js as
    an ES module the *entire* app dies at boot — leaving only the static
    sidebar HTML on screen. Note that a naive "backticks must be even" check
    does not catch it: `zoom` is a balanced pair.
    """
    start = _SRC.index("const css = `") + len("const css = `")
    end = _SRC.index("`", start)
    css = _SRC[start:end]

    # Rules from the top, middle and very end of the block. If the literal was
    # cut short, the tail selectors go missing.
    for selector in (
        ".board-modal-content",
        ".board-input",
        ".bd-skill-menu",
        ".board-folder-chip.selected",
        ".board-groups-menu",
        ".board-gskills-content",
    ):
        assert selector in css, f"CSS literal truncated before {selector}"
    # ...and it has to be closed by the real terminator, not by prose.
    assert _SRC[end:end + 2] == "`;"


def test_board_js_has_no_datalist():
    assert "<datalist" not in _SRC
    assert 'list="bd-skill-list"' not in _SRC


def test_picker_markup_is_a_combobox():
    assert 'role="combobox"' in _PICKER
    assert 'role="listbox"' in _PICKER
    # ids are namespaced per mount point so two pickers can coexist.
    assert "${idp}-skill-menu" in _PICKER
    # The caret opens the full list without typing.
    assert "${idp}-skill-caret" in _PICKER


def test_menu_is_anchored_inside_the_relative_combo_wrapper():
    # An absolutely-positioned menu needs its wrapper to establish the
    # containing block, or it escapes to the modal and lands anywhere.
    assert ".bd-skill-combo { position: relative;" in _SRC
    assert ".bd-skill-menu { position: absolute;" in _SRC


def test_picks_commit_on_mousedown_not_change():
    """The disappear bug: `change` fires on blur, so a clicked pick was lost."""
    assert "skillInput.addEventListener('change'" not in _PICKER
    assert re.search(
        r"skillMenu\.addEventListener\(\s*'mousedown'", _PICKER
    ), "menu picks must commit on mousedown, before the input's blur"


def test_mousedown_handlers_preserve_focus():
    """preventDefault keeps the pick (and menu-scrollbar drags) from blurring."""
    menu_handler = _PICKER[_PICKER.index("skillMenu.addEventListener('mousedown'"):]
    menu_handler = menu_handler[: menu_handler.index("});")]
    assert "e.preventDefault()" in menu_handler
    # ...and it must fire before the option lookup, so a scrollbar drag on the
    # menu body (no .bd-skill-opt under the cursor) also keeps focus.
    assert menu_handler.index("e.preventDefault()") < menu_handler.index(".bd-skill-opt")


def test_escape_is_delegated_to_the_menu_stack():
    """Escape must close the dropdown, not the whole dialog around it."""
    assert "from './escMenuStack.js';" in _SRC
    assert "registerMenuDismiss(" in _PICKER
    # The registration is released on close so the stack never holds a stale
    # entry that would eat a later Escape press.
    assert "unregEsc()" in _PICKER


def test_filter_covers_name_and_hint():
    assert "sk.name.toLowerCase().includes(q)" in _PICKER
    assert "sk.hint.toLowerCase().includes(q)" in _PICKER


def test_already_attached_skills_are_filtered_out():
    assert "assigned.has(sk.name.toLowerCase())" in _PICKER


@pytest.mark.parametrize("key", ["ArrowDown", "ArrowUp", "Enter"])
def test_keyboard_navigation_is_wired(key):
    assert f"'{key}'" in _PICKER


# ---------------------------------------------------------------------------
# Instant render — the chip must not wait for a close/reopen
# ---------------------------------------------------------------------------


def test_detail_signature_covers_skills():
    """The "chip only shows up after a reopen" bug.

    _reloadDetail() diffs _detailSignature() and skips the re-render when it is
    unchanged ("nothing visible changed → don't flicker"). The signature listed
    every other field of the dialog but not `skills`, so a freshly attached
    chip was fetched, compared equal, and thrown away — it surfaced only when
    the dialog was closed and reopened, which rebuilds the HTML unconditionally.
    """
    assert "t.skills" in _SIGNATURE, "_detailSignature must react to ticket skills"
    # Group defaults render as their own chips, so a group-scoped attach or the
    # (group) chip's ✕ must repaint too.
    assert "_groupByName(t.group)" in _SIGNATURE


def test_skill_writes_refresh_the_open_views():
    """Every writer repaints through one helper, tickets and groups alike."""
    refresh = _slice("async function _refreshSkillViews(", "async function _saveTicketSkills(")
    # _reloadDetail() reads group defaults out of _groups, which only
    # _fetchTickets() refills — so the order matters for inherited chips.
    assert refresh.index("_fetchTickets()") < refresh.index("_reloadDetail(")
    assert "await _reloadDetail(_detailId)" in refresh
    for writer in ("_saveTicketSkills", "_saveGroupSkills"):
        body = _SRC[_SRC.index(f"async function {writer}("):][:600]
        assert "_refreshSkillViews()" in body, f"{writer} must repaint after persisting"


def test_catalog_survives_the_re_render():
    """Every attach re-renders the dialog; a per-render fetch blanks the menu.

    The picker seeds itself from a module-level cache and revalidates in the
    background, so the dropdown never flashes "No skills installed" between
    two chips.
    """
    assert "let _skillCatalog = null;" in _SRC
    assert "if (_skillCatalog) useCatalog(_skillCatalog);" in _PICKER
    # ...and the background fetch still runs, so newly installed skills appear.
    assert "/api/skills" in _PICKER
    # One fetch site: the ticket dialog must not keep a private copy.
    assert _SRC.count("/api/skills") == 1


def test_picker_focus_is_carried_across_the_re_render():
    """Chips are added back-to-back — the re-render must not drop focus."""
    capture = _slice("function _captureDetailState(", "function _restoreDetailState(")
    assert "#bd-skill-input" in capture
    assert "skillFocused" in capture
    restore = _slice("function _restoreDetailState(", "// Returns true if it actually re-rendered")
    assert "st.skillFocused" in restore


# ---------------------------------------------------------------------------
# Group defaults get their own popup
# ---------------------------------------------------------------------------


def test_ticket_dialog_mounts_the_shared_picker():
    assert 'id="bd-skill-picker"' in _SRC
    assert "idPrefix: 'bd'" in _TICKET_WIRING
    assert "_mountSkillPicker(skillHost" in _TICKET_WIRING
    # The scope select still routes a pick to the group instead of the ticket.
    assert "_saveGroupSkills(g," in _TICKET_WIRING
    assert "_saveTicketSkills(id," in _TICKET_WIRING


def test_groups_button_opens_the_menu():
    assert 'id="board-groups-btn"' in _SRC
    assert "_toggleGroupsMenu(groupsBtn)" in _SRC
    menu = _slice("function _toggleGroupsMenu(", "// The group's default skills")
    # Every group is listed, and picking one opens that group's editor. The menu
    # used to open the skills popup directly; once groups gained a workspace,
    # folder and colour, skills stopped being the only thing to edit and the row
    # started opening the full manager instead.
    assert "_groups.map(" in menu
    assert "_openGroupManager(g.id)" in menu
    # Outside-click + Escape come from the shared helper rather than a
    # hand-rolled pair of listeners.
    assert "bindMenuDismiss(menu" in menu


def test_group_skills_stay_reachable_from_the_manager():
    """Skills editing moved one level deeper — it must not have been orphaned.

    The picker is still mounted by _openGroupSkillsDialog, but nothing on the
    board opens that dialog any more except the manager's skills button. Lose
    that one call and the whole group-skills picker becomes dead code no user
    can reach, with every other assertion in this file still passing.
    """
    assert "_openGroupSkillsDialog(g.id)" in _GROUP_MANAGER
    assert 'id="gm-skills"' in _GROUP_MANAGER or "#gm-skills" in _GROUP_MANAGER


def test_group_dialog_uses_the_same_picker_and_saves_immediately():
    assert "idPrefix: 'gs'" in _GROUP_DIALOG
    assert "_mountSkillPicker(" in _GROUP_DIALOG
    assert "_saveGroupSkills(" in _GROUP_DIALOG
    # Chips repaint from the refreshed list after every write.
    assert "renderChips()" in _GROUP_DIALOG


def test_group_dialog_rereads_the_group_after_each_write():
    """_refreshSkillViews() replaces _groups wholesale — a captured object goes
    stale, so a second edit would write the pre-edit list back."""
    assert "_groupById(groupId)" in _GROUP_DIALOG
    current = _GROUP_DIALOG[_GROUP_DIALOG.index("const current = ()"):]
    current = current[: current.index("\n")]
    assert "_groupById(groupId)" in current


def test_group_dialog_leaves_escape_to_an_open_dropdown():
    """Its keydown listener is capture-phase, so it would otherwise beat the
    ui.js arbiter and close the dialog out from under the open menu.

    The inline list is always visible, so it must be excluded from that guard —
    otherwise Escape would never reach the dialog at all.
    """
    assert ".bd-skill-menu:not(.bd-skill-menu-inline):not([hidden])" in _GROUP_DIALOG


def test_group_dialog_is_a_window_like_the_others():
    """Draggable, resizable and dockable through the shared helper."""
    assert "makeWindowDraggable(overlay" in _GROUP_DIALOG
    for opt in ("content,", "header,", "minWidth:", "minHeight:"):
        assert opt in _GROUP_DIALOG, f"missing window option {opt}"
    # Dragging must not start from the controls inside the header.
    assert "skipSelector:" in _GROUP_DIALOG


def test_group_dialog_shows_the_catalog_without_a_dropdown():
    """The 440px box with a 220px overlay menu showed ~2 skills and clipped the
    rest against .modal-content's overflow-y:auto. The manager window renders
    the list inline and sizes itself to actually read names plus hints."""
    assert "inline: true" in _GROUP_DIALOG
    assert ".board-gskills-content { width: min(620px, 94vw); height: min(560px, 84vh);" in _SRC
    # The inline list fills the window instead of hanging off the input.
    assert ".bd-skill-menu.bd-skill-menu-inline { position: static;" in _SRC
    assert "flex: 1; min-height: 0;" in _SRC


def test_inline_list_stays_open_and_repaints_after_a_write():
    """Always-open means open/close collapse to a repaint and a no-op — a blur
    close would hide the list whenever the filter box lost focus, and an Escape
    registration would eat the dialog's own Escape."""
    assert "if (inline) { renderMenu(); return; }" in _PICKER   # openMenu
    assert "const closeMenu = () => {\n    if (inline) return;" in _PICKER
    assert "if (inline) renderMenu();" in _PICKER               # first paint
    # assigned() only reports the new skill after the save round-trips, so the
    # owner repaints both views itself.
    assert "refresh: renderMenu" in _PICKER
    assert "picker?.refresh()" in _GROUP_DIALOG


def test_groups_menu_does_not_outlive_the_board():
    """It is appended to <body>, so closing the board must take it down."""
    force_close = _slice("function _forceClose(", "export function togglePanel(")
    assert "_closeGroupsMenu()" in force_close
    # ...and it tears down through its dismiss callback, not a raw remove(),
    # so the Escape stack never keeps a stale entry.
    assert "dismissOrRemove(document.getElementById(GROUPS_MENU_ID))" in _SRC
