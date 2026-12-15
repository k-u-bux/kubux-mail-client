"""Shared helpers for the kubux-mail-client windows and entry points."""
import os
import sys


def _silence_unattended_output() -> None:
    """Point fd 1 and fd 2 at /dev/null when there is no controlling terminal.

    journald — or any other capture of the launcher's streams — receives every
    byte written to fd 1 and fd 2: by Python (`print`, `warnings`, tracebacks,
    `logging`), by the Qt and GTK C libraries, and by child processes, which
    inherit the descriptors.  Gating `logging` and `warnings` cannot cover
    those, so the sinks themselves are closed: a window opened by the desktop
    session leaves no trace, while a launch from a terminal keeps its full
    streams.  An explicit shell redirection keeps the terminal and is
    therefore still honoured.

    Only GUI entry points call this — a command-line tool's stdout/stderr is
    its output channel (e.g. `get-message-id`, `send-mail`).  Runs at import
    time, *above* the imports below, so that nothing — Qt, the config helpers,
    a subprocess — can write before it.
    """
    try:
        os.close(os.open("/dev/tty", os.O_WRONLY))
    except OSError:
        pass
    else:
        return                    # started from a terminal: keep the streams
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)


_silence_unattended_output()

from PySide6.QtWidgets import (  # noqa: E402  (after the stream silencing)
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QHeaderView,
    QMessageBox, QDialog, QDialogButtonBox, QLabel, QTextEdit,
    QCheckBox, QAbstractItemView, QMenu, QToolTip, QInputDialog, QStyle,
)
from PySide6.QtCore import Qt, QSize, QPoint, QObject, QTimer, QMetaObject, QMimeData, QFileInfo
from PySide6.QtGui import (QFont, QKeySequence, QAction, QDrag, QPalette, QFontMetrics,
                           QAbstractFileIconProvider)
import logging
import sys
from pathlib import Path
import secrets
import os
import subprocess
import shutil
import tempfile
import email
from email import policy
from config import config, PALETTE_ROLES, DISABLED_TEXT_KEY
import re
import html2text
from bs4 import BeautifulSoup, Comment
import html
import shlex
from email.utils import parseaddr
from datetime import datetime, timezone
from importlib import import_module
from html2text import html2text

LOG_FORMAT = '%(asctime)s - %(levelname)s - %(message)s'


def _started_from_terminal() -> bool:
    """True if this process has a controlling terminal.

    stderr is the only log sink.  A window opened by the desktop session or a
    window manager has no controlling terminal, and its stderr is captured
    into journald, where mail content does not belong — so those launches log
    nothing.  An explicit redirection from a shell (`2>file`, `|& tee`) keeps
    the terminal and is still honoured: that choice is the user's.
    """
    try:
        fd = os.open("/dev/tty", os.O_WRONLY)
    except OSError:
        return False
    try:
        return os.isatty(fd)
    finally:
        os.close(fd)


def setup_logging(level: int = logging.INFO) -> None:
    """Route logging to stderr, but only when started from a terminal.

    Without a controlling terminal a NullHandler is installed instead: with no
    handler configured at all, `logging.lastResort` would still push WARNING
    and above to stderr — i.e. straight into the journal.
    """
    root = logging.getLogger()
    root.setLevel(level)
    if _started_from_terminal():
        logging.basicConfig(level=level, format=LOG_FORMAT)
    else:
        root.addHandler(logging.NullHandler())


def get_run_method ( mod_name ):
    return import_module( mod_name ).run


def preload_modules ( names ):
    """Import window modules ahead of the click that will need them.

    Import only -- never construct a widget here. Failures are logged, not fatal.
    """
    for name in names:
        try:
            import_module( name )
        except Exception as e:
            logging.warning(f"preload of {name} failed: {e}")


def _preload_chain ( names ):
    """Preload one module per event-loop turn, so paint and input keep flowing."""
    if not names:
        return
    preload_modules( names[ :1 ] )
    QTimer.singleShot( 0, lambda: _preload_chain( names[ 1: ] ) )


def setup_tooltip_font():
    """Set the tooltip font to match the popup font."""
    font = config.get_popup_font()
    QToolTip.setFont(font)
    # Set at app level for the QToolTip widget class — this is what actually sticks
    app = QApplication.instance()
    if app:
        app.setFont(font, "QToolTip")

# --- Color scheme ([colors] in config.toml) ---

# The desktop's palette, captured before the first scheme is applied, so that
# each application starts again from it: a key removed from the config then
# falls back to the desktop's color.
_desktop_palette = None

def _scheme_palette(base, colors):
    """The desktop palette *base* with the configured palette keys on top."""
    palette = QPalette(base)
    groups = (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive)
    for key, color in colors.items():
        if key == DISABLED_TEXT_KEY:
            continue
        role, also_disabled = PALETTE_ROLES[key]
        for group in groups + ((QPalette.ColorGroup.Disabled,) if also_disabled else ()):
            palette.setColor(group, role, color)
    disabled = colors.get(DISABLED_TEXT_KEY)
    if disabled is not None:
        for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                     QPalette.ColorRole.ButtonText):
            palette.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    return palette

def apply_color_scheme():
    """Make the [colors] palette keys the application palette.

    Called once in run_gui_app and again by Config.reload_config.  With no
    palette key configured the desktop's palette is left alone, or restored
    if an earlier scheme had replaced it.  Every window lives in this one
    QApplication, so the palette reaches all of them, dialogs and menus
    included; widgets without a palette of their own follow at once.
    """
    global _desktop_palette
    app = QApplication.instance()
    colors = config.get_palette_colors()
    if _desktop_palette is None:
        if not colors:
            return
        _desktop_palette = QPalette(app.palette())
    palette = _scheme_palette(_desktop_palette, colors)
    app.setPalette(palette)
    QToolTip.setPalette(palette)

class PlainFileIconProvider(QAbstractFileIconProvider):
    """File-dialog icons that only tell folders from files.

    Qt's default provider looks up a file-type icon for every entry in the
    icon theme.  With a theme that has few of them (hicolor), nearly every
    lookup misses after searching all theme folders, which made the first
    file dialog of a session take over ten seconds to appear.  These icons
    come from the widget style and need no lookup per file."""

    def __init__(self):
        super().__init__()
        style = QApplication.style()
        S = QStyle.StandardPixmap
        T = QAbstractFileIconProvider.IconType
        self._folder = style.standardIcon(S.SP_DirIcon)
        self._file = style.standardIcon(S.SP_FileIcon)
        self._by_type = {
            T.Computer: style.standardIcon(S.SP_ComputerIcon),
            T.Desktop:  style.standardIcon(S.SP_DesktopIcon),
            T.Trashcan: style.standardIcon(S.SP_TrashIcon),
            T.Network:  style.standardIcon(S.SP_DriveNetIcon),
            T.Drive:    style.standardIcon(S.SP_DriveHDIcon),
            T.Folder:   self._folder,
            T.File:     self._file,
        }

    def icon(self, arg):
        if isinstance(arg, QFileInfo):
            return self._folder if arg.isDir() else self._file
        return self._by_type[arg]

def use_plain_file_icons(dialog):
    """Give a QFileDialog the PlainFileIconProvider.  The dialog does not
    take ownership of its provider, so the dialog keeps a reference."""
    dialog._plain_icons = PlainFileIconProvider()
    dialog.setIconProvider(dialog._plain_icons)

def apply_row_height(table):
    """Give every row of *table* the height text font + 2 * vertical_padding.

    The height becomes the vertical header's default, so rows added later
    get it too, and the minimum is lowered to it so Qt does not round small
    heights up.  The minimum is set first: Qt clamps the default to it.
    Called at setup and again on config changes."""
    height = QFontMetrics(config.get_text_font()).height() + 2 * config.get_vertical_padding()
    header = table.verticalHeader()
    header.setMinimumSectionSize(height)
    header.setDefaultSectionSize(height)
    for row in range(table.rowCount()):
        table.setRowHeight(row, height)

def dimmed_text_color():
    """Text color for something shown but not in effect: an unattached tag,
    an unavailable toggle.  The palette's disabled button text."""
    return QApplication.palette().color(QPalette.ColorGroup.Disabled,
                                        QPalette.ColorRole.ButtonText)

def css_color(color):
    """A QColor in style-sheet syntax, alpha included (Qt's rgba takes 0-255)."""
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {color.alpha()})"

def button_text_style(color):
    """Style sheet for a QPushButton with the text color *color*."""
    return f"QPushButton {{ color: {css_color(color)}; }}"

def dimmed_button_style():
    """Style sheet for a QPushButton whose text is dimmed (see dimmed_text_color)."""
    return button_text_style(dimmed_text_color())

def output_of_cmd(cmd_str: str) -> str:
    """
    Executes a shell command and returns its stdout as a stripped string.
    Fails hard on any error or non-zero exit code.
    """
    args = shlex.split(cmd_str)
    output = subprocess.check_output(args, stderr=subprocess.STDOUT, text=True)
    return output.strip()

def get_db_path():
    return ( output_of_cmd( "notmuch config get database.path" ) )

def font_to_html_style(font: QFont) -> str:
    family = font.family()
    size = font.pointSize()
    weight = "bold" if font.bold() else "normal"
    style = "italic" if font.italic() else "normal"
    return (f"font-family: '{family}'; "
            f"font-size: {size}pt; "
            f"font-weight: {weight}; "
            f"font-style: {style};")

def create_summary_text( list_of_strings ) -> str:
    contents = ""
    for str in list_of_strings:
        if str:
            contents = contents + f"<p>{html.escape(str)}</p>"
    return (
        f"<div style=\"white-space: pre-wrap;\">"+
        contents+
        f"</div>"
    )

def html_to_plain_text(html_content: str) -> str:
    if not html_content:
        return ""

    return html2text( html_content )

    soup = BeautifulSoup(html_content, "html.parser")

    # 1. Cleanup non-content tags
    for element in soup(["script", "style", "head", "meta", "title"]):
        element.decompose()

    # 2. Transform links: <a>label</a> -> <a>label (url)</a>
    for a in soup.find_all('a', href=True):
        url = a['href']
        label = a.get_text(strip=True)
        if url.startswith('mailto:'):
            url = url[7:]
        
        # Only append URL if it's not identical to the label
        if label != url:
            new_content = f"{label} ({url})"
            a.string = new_content

    # 3. Structural whitespace: Insert newlines before block elements
    for tag in soup.find_all(['p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3']):
        tag.insert_before('\n')

    # 4. Extract text with a separator to prevent word-clumping
    text = soup.get_text(separator=' ')

    # 5. Decode all entities and normalize whitespace
    text = html.unescape(text)
    
    # Procedural cleanup of whitespace and empty lines
    lines = (line.strip() for line in text.splitlines())
    return '\n'.join(line for line in lines if line)

def html_to_plain_text_b(html_content: str) -> str:
    if not html_content:
        return ""

    # Parse with the built-in parser
    soup = BeautifulSoup(html_content, "html.parser")

    # 1. Kill all script, style, and font tags
    # Also kill 'head' and 'meta' if they exist in the blob
    for element in soup(["script", "style", "font", "head", "meta", "title"]):
        element.decompose()

    # 2. Remove HTML comments
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    # 3. Handle line breaks: 
    # Insert a literal newline before every block-level tag to prevent words from sticking
    for tag in soup.find_all(['p', 'div', 'br', 'li', 'tr']):
        tag.insert_before('\n')

    # 4. Extract text
    # separator=' ' ensures inline tags don't merge words: <span>A</span><span>B</span> -> A B
    text = soup.get_text(separator=' ')

    # 5. Final Cleanup
    # html.unescape handles EVERY entity (&trade;, &#9993;, etc.)
    text = html.unescape(text)

    # Consolidate whitespace
    lines = (line.strip() for line in text.splitlines())
    # Drop empty lines but keep single breaks between paragraphs
    chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
    return '\n'.join(chunk for chunk in chunks if chunk)

def html_to_plain_text_stupid(html_content: str) -> str:
    h = html2text.HTML2Text()
    h.ignore_links = False  # Keep URLs in the text
    h.body_width = 0        # Don't wrap lines automatically
    return h.handle(html_content).strip()

def html_to_plain_text_hack(html_content):
    """
    Converts a string of HTML content to plain text.
    
    This function strips HTML tags and cleans up resulting whitespace.
    It is designed for simple conversions, like for email quoting, and may
    not perfectly render complex HTML structures.
    """
    if not html_content:
        return ""
    
    # 1. Remove script and style elements
    text = re.sub(r'<(script|style).*?>.*?</\1>', '', html_content, flags=re.DOTALL | re.IGNORECASE)
    
    # 2. Replace <br> and <p> with newlines for better structure
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</p>', '\n', text, flags=re.IGNORECASE)
    
    # 3. Strip all other HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    
    # 4. Decode HTML entities
    # Note: A more robust solution might use html.unescape, but for now we handle common ones.
    text = text.replace('&nbsp;', ' ').replace('&', '&').replace('<', '<').replace('>', '>')
    
    # 5. Consolidate whitespace
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    
    return text.strip()

def extract_email_text(file_path: Path) -> str:
    """
    Extracts the subject, from, to, cc, and plain text body from an email file
    to use for classification.
    """
    try:
        with open(file_path, 'rb') as f:
            msg = email.message_from_binary_file(f, policy=policy.default)

        subject = msg.get("Subject", "")
        from_field = msg.get("From", "")
        to_field = msg.get("To", "")
        cc_field = msg.get("Cc", "")

        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                if ctype == 'text/plain':
                    body = part.get_content()
                    break
        else:
            body = msg.get_content()

        return f"Subject: {subject}\nFrom: {from_field}\nTo: {to_field}\nCc: {cc_field}\n\n{body}"
    except Exception as e:
        sys.stderr.write(f"Error processing {file_path}: {e}\n")
        return ""

def create_date_item ( timestamp ):
    """Creates a sortable QTableWidgetItem for the date."""
    if not isinstance(timestamp, (int, float)):
        timestamp = 0
        
    dt = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone()
    date_string = dt.strftime("%Y-%m-%d %H:%M")
    
    item = QTableWidgetItem(date_string)
    item.setData(Qt.ItemDataRole.UserRole, timestamp)
    return item

# Custom dialog for displaying copyable error messages
class CopyableErrorDialog(QDialog):
    """Dialog for displaying a copyable error message.

    Fonts by role: the message body is selectable text meant to be copied into a
    bug report, so it follows the text font -- the same split MailSourceViewer
    uses for its raw mail source.  The dialog chrome (label, buttons) follows
    the interface font.
    """

    def __init__(self, title, message, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(500)
        self.setFont(config.get_interface_font())
        
        layout = QVBoxLayout(self)
        
        label = QLabel("The following error occurred:")
        layout.addWidget(label)
        
        self.text_edit = QTextEdit()
        self.text_edit.setReadOnly(True)
        self.text_edit.setFont(config.get_text_font())
        self.text_edit.setPlainText(message)
        layout.addWidget(self.text_edit)
        
        button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        button_box.accepted.connect(self.accept)
        layout.addWidget(button_box)

def display_error(parent, title, message):
    dialog = CopyableErrorDialog( title, message, parent=parent )
    dialog.exec()

def log_and_display_error(parent, title, message):
    """Log an error and show it in a copyable diagnostics dialog."""
    logging.error(f"{title}: {message}")
    display_error(parent, title, message)

def message_box(parent, title, message, font, icon=QMessageBox.Icon.Warning):
    """Show a modal notice.

    Qt builds message boxes as top-level windows, so they never inherit a font
    from the widget they were opened from; every caller states the font it
    wants.  A diagnostic worth copying belongs in display_error() instead: that
    dialog is selectable and sets the text font for its body.
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(icon)
    box.setText(message)
    box.setFont(font)
    box.exec()

def ask_text(parent, title, label, font):
    """Prompt for a single line of text; returns None when cancelled.

    Same rule as message_box: a top-level window, so the caller states the font.
    """
    dialog = QInputDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setLabelText(label)
    dialog.setFont(font)
    if dialog.exec() != QDialog.Accepted:
        return None
    return dialog.textValue()

def decision_dialog(parent, title, message, yes_text, no_text, font):
    """Show a yes/no decision dialog; return True if 'yes' was chosen."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(message)
    box.setFont(font)
    yes_btn = box.addButton(yes_text, QMessageBox.YesRole)
    box.addButton(no_text, QMessageBox.NoRole)
    box.exec()
    return box.clickedButton() == yes_btn

# drafts
def create_draft(parent, identity_dict):
    """Creates a new draft file for the given identity."""
    try:
        # Use the 'drafts' path from the identity, or fall back to the default
        drafts_path_str = identity_dict.get('drafts', "~/.local/share/kubux-mail-client/mail/drafts")
        drafts_path = Path(drafts_path_str).expanduser()
        template_path_str = identity_dict.get('template', "~/.config/kubux-mail-client/draft_template.eml")
        template_path = Path(template_path_str).expanduser()

        # Create the directory if it doesn't exist
        drafts_path.mkdir(parents=True, exist_ok=True)
        
        # Create a unique filename with a timestamp and a random component
        timestamp_str = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
        random_component = secrets.token_hex(16)
        draft_filename = f"{timestamp_str}-{random_component}.eml"
        draft_path = drafts_path / draft_filename
        
        # Create the draft file by copying the template or creating a minimal one
        if template_path.is_file():
            shutil.copyfile(template_path, draft_path)
            logging.info(f"Created new draft file at {draft_path} from template.")
        else:
            logging.warning(f"Template file not found at {template_path}. Creating a minimal draft instead.")
            with open(draft_path, "w", encoding="utf-8") as f:
                f.write(f"From: {identity_dict['name']} <{identity_dict['email']}>\n")
                f.write("To: \n")
                f.write(f"Cc: {identity_dict['name']} <{identity_dict['email']}>\n")
                f.write("Subject: \n\n")
        get_run_method( "edit-mail" )( str(draft_path) )
        logging.info(f"Launched mail editor for new draft: {draft_path}")
    except Exception as e:
        logging.error(f"Failed to create draft or launch editor: {e}")
        display_error(parent, "Action Error", f"Could not complete the action:\n\n{e}")

def create_new_mail_menu(parent):
    """Creates and displays a menu for selecting an email identity."""
    identities = config.get_identities()
    if not identities:
        display_error(parent, "Identities not found", "No email identities are configured. Please check your config file.")
        return

    menu = QMenu(parent)
    menu.setFont(config.get_menu_font())
    for identity in identities:
        action_text = f"From: {identity.get('name', '')} <{identity.get('email', '')}>"
        action = menu.addAction(action_text)
        action.triggered.connect(lambda checked, i=identity: create_draft(parent,i))

    # Get the position of the New Mail button and show the menu
    button_pos = parent.new_mail_button.mapToGlobal(QPoint(0, parent.new_mail_button.height()))
    menu.exec(button_pos)

def launch_drafts_manager(parent, identity_dict):
    """Launches the drafts manager script for a given identity's drafts folder."""
    try:
        drafts_path_str = identity_dict.get('drafts', "~/.local/share/kubux-mail-client/mail/drafts")
        drafts_path = str( Path(drafts_path_str).expanduser() )
        drafts_email = identity_dict.get('email', "" )
        get_run_method( "open-drafts" )( drafts_path, drafts_email )
        logging.info(f"Launched drafts manager for directory: {drafts_path}")
    except Exception as e:
        logging.error(f"Failed to launch drafts manager: {e}")
        display_error(parent, "Launch Error", f"Could not launch open-drafts.py:\n\n{e}")

def normalize_address (addr_string):
    _, extracted_addr = parseaddr(addr_string)
    return extracted_addr.lower()

def match_address (header, address):
    return ( normalize_address( header ) == normalize_address( address ) )

def find_identity( sender_email ):
    if not sender_email:
        return None
    sender_email = sender_email.casefold()
    for i in config.get_identities():
        if sender_email == ( i.get('email') or "" ).casefold():
            return i
    return None

def split_addresses(text):
    """Split an address-list into (start, end) spans of each address.
    Handles RFC 5322 §3.4: quoted strings, angle-addr, domain literals,
    nested comments, and quoted-pair escapes. A comma separates addresses
    only when none of these constructs is open.

    Used by the viewer's header table (address under the pointer) and by
    the editor's address fields (validation highlighting, sanitizing)."""
    spans = []
    start = 0
    in_quote = False
    in_angle = False
    in_bracket = False
    comment_depth = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '\\' and i + 1 < n:      # quoted-pair escape
            i += 2
            continue
        if in_quote:
            if c == '"':
                in_quote = False
        elif in_angle:
            if c == '>':
                in_angle = False
        elif in_bracket:
            if c == ']':
                in_bracket = False
        elif comment_depth:
            if c == '(':
                comment_depth += 1
            elif c == ')':
                comment_depth -= 1
        else:
            if c == '"':
                in_quote = True
            elif c == '<':
                in_angle = True
            elif c == '[':
                in_bracket = True
            elif c == '(':
                comment_depth = 1
            elif c == ',':
                spans.append((start, i))
                start = i + 1
        i += 1
    if start < n:
        spans.append((start, n))
    return spans

# --- Shared GUI boilerplate (used by all GUI scripts) ---

def start_text_drag(source, text, actions):
    """Run a platform drag that carries *text* as plain text from *source*.

    Blocks until the drop or cancel and returns the action the target chose
    (Qt.IgnoreAction when nothing was dropped).  *actions* are the actions
    the source allows; a target asking for another one gets Qt's fallback to
    the default action.  Used by both header widgets: the editor's address
    fields offer copy and move, the viewer's header table copy only.
    """
    mime_data = QMimeData()
    mime_data.setText(text)
    drag = QDrag(source)
    drag.setMimeData(mime_data)
    return drag.exec(actions)

_keep_alive = []

def show_window(widget):
    """Show a top-level widget, keeping a reference so it isn't garbage-collected."""
    _keep_alive.append(widget)
    widget.setAttribute(Qt.WA_DeleteOnClose)
    widget.destroyed.connect(lambda: _keep_alive.remove(widget))
    widget.show()

def run_gui_app(run_func, *args, preload=()):
    """Set up the QApplication and run the given run_func(*args) inside it.

    `preload` names window modules to import once this window is up, so the first
    click that opens one does not pay the import. It cannot help the first window
    of a process -- nothing is running yet to preload from.
    """
    app = QApplication(sys.argv)
    from event_filter import global_drag_filter
    app.installEventFilter(global_drag_filter)
    app.setApplicationName("KubuxMailClient")
    setup_tooltip_font()
    apply_color_scheme()
    run_func(*args)
    if preload:
        QTimer.singleShot( 0, lambda: _preload_chain( tuple( preload ) ) )
    app.exec()

def edit_drafts_menu(parent, button):
    """Menu of identities; launches open-drafts.py for the selected identity."""
    identities = config.get_identities()
    if not identities:
        display_error(parent, "Identities not found", "No email identities are configured. Please check your config file.")
        return

    menu = QMenu(parent)
    menu.setFont(config.get_menu_font())
    for identity in identities:
        action_text = f"From: {identity.get('name', '')} <{identity.get('email', '')}>"
        action = menu.addAction(action_text)
        action.triggered.connect(lambda checked, i=identity: launch_drafts_manager(parent, i))

    button_pos = button.mapToGlobal(button.rect().bottomLeft())
    menu.exec(button_pos)

def edit_config_action(parent):
    """Open the config file in the default editor."""
    try:
        subprocess.Popen(["xdg-open", config.config_path])
        logging.info(f"Launched xdg-open {config.config_path}")
    except Exception as e:
        logging.error(f"Failed to launch config editor: {e}")
        display_error(parent, "Launch Error", f"Could not launch config editor:\n\n{e}")

# --- Shared table/tag helpers (used by show-query-results.py and view-thread.py) ---

def get_row_tags(table, row):
    """Tags from the UserRole payload stored in (row, 0)."""
    item = table.item(row, 0)
    if not item:
        return []
    data = item.data(Qt.ItemDataRole.UserRole)
    return data.get("tags", []) if data else []

def row_has_tag(table, row, tag):
    return tag in get_row_tags(table, row)

def each_selected_row(table):
    """Unique row indices of all selected items."""
    return list(set(item.row() for item in table.selectedItems()))

def toggle_row_tag(table, row, tag, apply_tag):
    """apply_tag(op, row) is called with '+tag' or '-tag'."""
    op = f"-{tag}" if row_has_tag(table, row, tag) else f"+{tag}"
    apply_tag(op, row)

def tag_dialog(parent):
    text = ask_text(parent, "Tags", "+/-tag(s) (separated by commas):",
                    config.get_popup_font())
    return [t.strip() for t in text.split(',')] if text else []


def apply_tag_to_selected(table, apply_tag, op_getter):
    """Apply a tag operation to every selected row. op_getter(row) returns the op."""
    for row in each_selected_row(table):
        apply_tag(op_getter(row), row)

def get_sender_receiver(message, config):
    """'From' if not me, else 'to: <To>'."""
    to_field = message.get("headers", {}).get("To", "unknown <nobody@nowhere.net>")
    from_field = message.get("headers", {}).get("From", "unknown <nobody@nowhere.net>")
    authors_string_list = [from_field] if isinstance(from_field, str) else from_field
    if not config.is_me(authors_string_list):
        return from_field
    return "to: " + to_field

def get_sender(message, config):
    """'From' if not me, else 'to: <To>'."""
    from_field = message.get("headers", {}).get("From", "unknown <nobody@nowhere.net>")
    authors_string_list = [from_field] if isinstance(from_field, str) else from_field
    return f"from: {from_field}"

def get_receiver(message, config):
    """'From' if not me, else 'to: <To>'."""
    to_field = message.get("headers", {}).get("To", "unknown <nobody@nowhere.net>")
    to_string_list = [to_field] if isinstance(to_field, str) else to_field
    return f"to: {to_field}"

def get_cc_receiver(message, config):
    """'From' if not me, else 'to: <To>'."""
    cc_field = message.get("headers", {}).get("Cc", "")
    cc_string_list = [cc_field] if isinstance(cc_field, str) else cc_field
    return f"cc: {cc_field}" if cc_field else None

def setup_key_bindings(window, actions):
    """Bind config keybindings to actions on the given window."""
    for name, func in actions.items():
        key_seq = config.get_keybinding(name)
        if key_seq:
            action = QAction(window)
            action.setShortcut(QKeySequence(key_seq))
            action.triggered.connect(func)
            window.addAction(action)

# end of file
