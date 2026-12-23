#!/usr/bin/env python3

import common  # noqa: F401  (first import: closes stdout+stderr for unattended launches)

import sys
import argparse
import os
import email
from email import policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
import tempfile
import re
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QPlainTextEdit, QHBoxLayout,
    QPushButton, QLineEdit, QListWidget, QSplitter, QMessageBox, QDialog,
    QFormLayout, QLabel, QFileDialog, QSizePolicy, QMenu, QComboBox,
    QDialogButtonBox, QGroupBox, QAbstractItemView
)
from PySide6.QtCore import Qt, QSize, QObject, QEvent
from PySide6.QtGui import QFont, QAction, QKeySequence, QDrag
import logging
import mimetypes
import subprocess
import email.utils
import shutil
from datetime import datetime
import secrets
import base64
import re
from email.header import Header

from config import config, Config
from common import display_error, show_window, run_gui_app, setup_logging, stretch_file_dialog_columns
from header_widget_editable import MailHeaderEditableWidget

# Set up logging: stderr, but only when started from a terminal (setup_logging)
setup_logging()

def send_failure_reason(stderr: str) -> str:
    """Diagnostics from the send-mail worker, ready to append to an error dialog.

    send-mail.py logs to stderr as "<timestamp> - LEVEL - <reason>" and exits
    non-zero; without this the user only ever saw the exit code.  The last
    ERROR line is the reason, and the "Moved file to:" line says where the
    message ended up (failed_dir), so both are surfaced.
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    reason = ""
    moved = ""
    for line in lines:
        if " - ERROR - " in line:
            reason = line.split(" - ERROR - ", 1)[1].strip()
        elif "Moved file to:" in line:
            moved = line.split("Moved file to:", 1)[1].strip()
    if not reason and lines:
        reason = lines[-1]
    text = f"\n\nReason: {reason}" if reason else ""
    if moved:
        text += f"\nMessage moved to: {moved}"
    return text

class BodyEdit(QPlainTextEdit):
    """The mail body.  Shift+Tab does nothing here; by default Qt would move
    to a header field (see the next_field / previous_field bindings)."""
    def event(self, event):
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Backtab:
            return True
        return super().event(event)

# --- Mail Editor Main Class ---

class MailEditor(QMainWindow):
    def __init__(self, parent=None, mail_file_path=None, change_id=False):
        super().__init__(parent)
        self.setWindowTitle("Kubux Mail Client - Editor")
        self.resize(QSize(1024, 768))
        
        self.attachments = []
        self.mail_file_path = Path(mail_file_path).expanduser() if mail_file_path else None
        self.draft_message = self.parse_draft_mail(self.mail_file_path) if self.mail_file_path else None
        self.message_id_loc = None
        self.current_signature = ""
        
        if self.draft_message is None and self.mail_file_path and self.mail_file_path.exists():
            self.close()
            return
        
        # Extract message ID before setting up UI
        if self.draft_message:
            message_id = self.draft_message.get('Message-ID', '')
            if message_id:
                try:
                    self.message_id_loc, _ = message_id.split('@', 1)
                except ValueError:
                    # Generate a new message ID if splitting fails
                    self.message_id_loc = email.utils.make_msgid().split('@')[0]
            else:
                # Generate a new message ID if none exists
                self.message_id_loc = email.utils.make_msgid().split('@')[0]
        else:
            # Generate a new message ID for new messages
            self.message_id_loc = email.utils.make_msgid().split('@')[0]

        if change_id:
            self.message_id_loc = email.utils.make_msgid().split('@')[0]

        self.setup_ui()
        self.setup_key_bindings()
        self.populate_from_draft()

    def parse_draft_mail(self, mail_file_path):
        """Parses an email file to get headers and content for drafting."""
        if not mail_file_path or not mail_file_path.exists():
            return None
        
        try:
            with open(mail_file_path, 'rb') as f:
                return email.message_from_binary_file(f, policy=policy.default)
        except Exception as e:
            logging.error(f"Failed to parse draft mail file: {e}")
            display_error(self, "Parsing Error", f"Failed to parse draft mail file:\n{e}")
            return None

    def setup_ui(self):
        central_widget = QWidget()
        central_widget.setFont(config.get_text_font())
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(8, 8, 8, 8)

        top_bar = QWidget()
        top_bar_layout = QHBoxLayout(top_bar)
        top_bar_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.addWidget(top_bar)

        self.add_attachments_button = QPushButton("Attachments")
        self.add_attachments_button.setFont(config.get_interface_font())
        self.add_attachments_button.clicked.connect(self.add_attachments)
        top_bar_layout.addWidget(self.add_attachments_button)
        
        self.more_headers_button = QPushButton("More Headers")
        self.more_headers_button.setFont(config.get_interface_font())
        self.more_headers_button.clicked.connect(self.toggle_more_headers)
        top_bar_layout.addWidget(self.more_headers_button)
        top_bar_layout.addStretch()

        self.discard_button = QPushButton("Discard")
        self.clone_button = QPushButton("Clone")
        self.save_button = QPushButton("Save")
        self.send_button = QPushButton("Send")
        self.clone_button.setFont(config.get_interface_font())
        self.send_button.setFont(config.get_interface_font())
        self.save_button.setFont(config.get_interface_font())
        self.discard_button.setFont(config.get_interface_font())
        
        self.send_button.clicked.connect(self.send_message)
        self.clone_button.clicked.connect(self.clone_message)
        self.save_button.clicked.connect(self.save_message)
        self.discard_button.clicked.connect(self.discard_draft)

        top_bar_layout.addWidget(self.discard_button)
        top_bar_layout.addWidget(self.clone_button)
        top_bar_layout.addWidget(self.save_button)
        top_bar_layout.addWidget(self.send_button)

        # Create header widget
        self.headers_widget = MailHeaderEditableWidget(central_widget, config, self.draft_message)
        self._update_more_headers_button()
        Config.register_callback(self._on_config_changed)
        # main_layout.addWidget(self.headers_widget)
        
        # Populate the "From" field with available identities
        self.populate_from_field()

        # Swap the signature when the From identity changes
        combo = self.headers_widget.editors["from_edit"]
        combo.currentIndexChanged.connect(self._on_from_changed)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        main_layout.addWidget(self.splitter)

        self.splitter.addWidget( self.headers_widget );

        self.body_edit = BodyEdit()
        self.body_edit.setContentsMargins(0, 0, 0, 0)
        self.body_edit.setFont(config.text_font)
        self.splitter.addWidget(self.body_edit)

        attachments_group = QWidget()
        attachments_layout = QVBoxLayout(attachments_group)
        attachments_layout.setContentsMargins(0, 0, 0, 0)
        
        self.attachments_list = QListWidget()
        self.attachments_list.setFont(config.get_attachment_font())
        self.attachments_list.setMaximumHeight(80)
        self.attachments_list.setAcceptDrops(True)
        self.attachments_list.setDragDropMode(QListWidget.DragDropMode.DropOnly)
        self.attachments_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.attachments_list.customContextMenuRequested.connect(self.show_attachment_context_menu)
        self.attachments_list.setSelectionMode(QAbstractItemView.MultiSelection)
        self.attachments_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        
        attachments_layout.addWidget(self.attachments_list)
        
        self.splitter.addWidget(attachments_group)
        self.splitter.setSizes([200, 700, 100])

        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        
        self.attachments_list.dragEnterEvent = self.dragEnterEvent
        self.attachments_list.dragMoveEvent = self.dragMoveEvent
        self.attachments_list.dropEvent = self.dropEvent

    def setup_key_bindings(self):
        actions = {
            "undo": self.body_edit.undo,
            "redo": self.body_edit.redo,
            "cut": self.body_edit.cut,
            "copy": self.body_edit.copy,
            "paste": self.body_edit.paste,
            "select_all": self.body_edit.selectAll,
            "zoom_in": lambda: self.body_edit.zoomIn(1),
            "zoom_out": lambda: self.body_edit.zoomOut(1),
            "next_field": lambda: self.cycle_fields(1),
            "previous_field": lambda: self.cycle_fields(-1),
        }

        for name, func in actions.items():
            key_seq = config.get_keybinding(name)
            if key_seq:
                action = QAction(self)
                action.setShortcut(QKeySequence(key_seq))
                action.triggered.connect(func)
                self.addAction(action)

        discard_key_seq = config.get_keybinding("quit_action")
        if discard_key_seq:
            discard_action = QAction("Discard", self)
            discard_action.setShortcut(QKeySequence(discard_key_seq))
            discard_action.triggered.connect(self.discard_draft)
            self.addAction(discard_action)
            
    def cycle_fields(self, step):
        """Move the cursor to the next (step 1) or previous (step -1) field:
        the visible header fields from top to bottom, then the body, and
        around again.  From anywhere else, enter at the first or last one."""
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()  # an open completion list would keep getting the keys
        fields = [editor for editor in self.headers_widget.editors.values() if not editor.isHidden()]
        fields.append(self.body_edit)
        current = self.focusWidget()
        if current in fields:
            target = fields[(fields.index(current) + step) % len(fields)]
        else:
            target = fields[0 if step > 0 else -1]
        target.setFocus(Qt.FocusReason.ShortcutFocusReason)
        if target is not self.body_edit:
            self.headers_widget.ensureWidgetVisible(target)

    def populate_from_field(self):
        """Populate the From field with available identities."""
        identities = config.get_setting("email_identities", "identities", [])
        from_options = []
        
        for identity in identities:
            if isinstance(identity, dict) and "name" in identity and "email" in identity:
                display_text = f"{identity['name']} <{identity['email']}>"
                from_options.append((display_text, identity['email']))
            elif isinstance(identity, str):
                from_options.append((identity, identity))
                
        # Pass the options to the header widget
        self.headers_widget.set_from_options(from_options)
        
        # If we have a draft message, set the current From value
        if self.draft_message and 'From' in self.draft_message:
            self.headers_widget.set_from_options(from_options, self.draft_message['From'])

    def populate_from_draft(self):
        """Populate body and attachments from the draft message."""
        if not self.draft_message:
            return
        
        # The headers are already populated by the MailHeaderEditableWidget
        # Just populate the body and attachments
        
        # Find and set the body text
        plain_text_body = ""
        for part in self.draft_message.walk():
            if part.get_content_type() == 'text/plain' and not part.get_filename():
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    plain_text_body = payload.decode('utf-8', errors='replace')
                else:
                    plain_text_body = str(payload) if payload else ""
                break
        # Append the signature for the draft's From identity
        from_addr = email.utils.parseaddr(self.draft_message.get('From', ''))[1]
        signature = config.get_signature(from_addr)
        if signature:
            self.current_signature = signature
            # A saved or cloned draft already ends with the signature;
            # do not append it a second time
            if plain_text_body.rstrip().endswith(f"\n-- \n{signature}".rstrip()):
                plain_text_body = plain_text_body.rstrip()
            else:
                plain_text_body = f"{plain_text_body}\n-- \n{signature}"
        self.body_edit.setPlainText(plain_text_body)

        # Find and add any attachments
        for part in self.draft_message.walk():
            if part.get_content_disposition() == 'attachment':
                filename = part.get_filename()
                if filename:
                    self.attachments.append(part)
                    self.attachments_list.addItem(filename)

    def _on_from_changed(self):
        """Swap the signature when the From identity changes."""
        if not hasattr(self, 'body_edit'):
            return
        combo = self.headers_widget.editors["from_edit"]
        from_addr = email.utils.parseaddr(combo.currentText())[1]
        new_sig = config.get_signature(from_addr)
        # Remove the old signature block (from the last "-- " separator to end)
        text = self.body_edit.toPlainText()
        idx = text.rfind("\n-- \n")
        if idx != -1:
            text = text[:idx]
        if new_sig:
            text = f"{text}\n-- \n{new_sig}"
        self.current_signature = new_sig
        self.body_edit.setPlainText(text)

    def toggle_more_headers(self):
        """Toggle visibility of additional header fields."""
        self.headers_widget.toggle_more_headers()
        self._update_more_headers_button()

    def _on_config_changed(self):
        """Re-apply the colors after a config reload.  The application
        palette has already been switched (apply_color_scheme); the header
        labels and the address highlighting need a nudge."""
        self.headers_widget.update_colors()

    def closeEvent(self, event):
        Config.unregister_callback(self._on_config_changed)
        super().closeEvent(event)

    def _update_more_headers_button(self):
        is_visible = self.headers_widget.more_headers_visible
        self.more_headers_button.setText("Less Headers" if is_visible else "More Headers")
        
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            
    def dropEvent(self, event):
        for url in event.mimeData().urls():
            file_path = url.toLocalFile()
            if os.path.isfile(file_path):
                self.add_one_attachment(file_path)
        event.acceptProposedAction()

    def show_attachment_context_menu(self, pos):
        item = self.attachments_list.itemAt(pos)
        if item:
            selected_items = self.attachments_list.selectedItems()

            menu = QMenu(self)
            menu.setFont(config.get_menu_font())

            remove_action = QAction("Remove", self)
            open_action = QAction("Open", self)
            if selected_items:
                remove_action.triggered.connect(self.remove_attachment_selected)
                open_action.triggered.connect(self.open_attachment_selected)
            else:
                remove_action.triggered.connect(lambda: self.remove_attachment(item))
                open_action.triggered.connect(lambda: self.open_attachment(item))

            menu.addAction(remove_action)
            menu.addAction(open_action)
            menu.exec(self.attachments_list.mapToGlobal(pos))

    def add_one_attachment(self, file_path):
        file_path = Path(file_path)
        try:
            mimetype, _ = mimetypes.guess_type(file_path)
            if mimetype is None:
                mimetype = 'application/octet-stream'
            maintype, subtype = mimetype.split('/')
            with open(file_path, 'rb') as f:
                part = email.message.EmailMessage()
                part.set_content(f.read(), maintype=maintype, subtype=subtype)
                part.add_header('Content-Disposition', 'attachment', filename=file_path.name)
                self.attachments.append(part)
                self.attachments_list.addItem(file_path.name)
        except Exception as e:
            display_error(self, "Failed to Add Attachment", f"Failed to add attachment:\n{e}")

    def add_attachments(self):
        # The desktop's native chooser owns its font; a Qt font setting does
        # not reach it.
        dialog = QFileDialog(self, "Add Attachments")
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        dialog.setFont(config.get_interface_font())
        dialog.resize(QSize(1024, 768))
        stretch_file_dialog_columns(dialog)
        if dialog.exec():
            file_paths = dialog.selectedFiles()
            for file_path in file_paths:
                self.add_one_attachment( file_path )
    
    def remove_attachment_selected(self):
        for item in self.attachments_list.selectedItems():
            self.remove_attachment(item)

    def remove_attachment(self, item):
        row = self.attachments_list.row(item)
        if 0 <= row < len(self.attachments):
            del self.attachments[row]
            self.attachments_list.takeItem(row)

    def open_attachment_selected(self):
        for item in self.attachments_list.selectedItems():
            self.open_attachment(item)

    def open_attachment(self, item):
        """
        Opens the selected attachment by writing its raw content to a temporary file
        and using the system's default application to open it.
        """
        try:
            part_index = self.attachments_list.row(item)
            
            if not (0 <= part_index < len(self.attachments)):
                # Fail hard: index out of bounds
                raise IndexError(f"Invalid attachment index: {part_index}")
            
            attachment_part = self.attachments[part_index]
            
            # 1. Get the filename from the Content-Disposition header
            content_disp = attachment_part.get('Content-Disposition', '')
            filename = ''
            if 'filename=' in content_disp:
                # Robust extraction of the filename parameter
                match = re.search(r'filename=["\']?([^;"\s]+)["\']?', content_disp)
                if match:
                    filename = match.group(1)
                    
            if not filename:
                filename = f"attachment_{part_index}.bin" # Default extension for safety
                
            # 2. Get the content, accommodating both bytes (binary) and string (text) payloads
            payload_data = attachment_part.get_payload(decode=True) 
            
            if isinstance(payload_data, bytes):
                payload_bytes = payload_data
            elif isinstance(payload_data, str):
                # If it's a decoded string (i.e., a text attachment), encode it back 
                # to bytes for writing to the binary file handle.
                payload_bytes = payload_data.encode(
                    attachment_part.get_content_charset() or 'utf-8', 
                    errors='replace'
                )
            else:
                display_error(self, "type error", f"Attachment payload has unexpected type: {type(payload_data).__name__}")
                return

            # 3. Write to a temporary file
            temp_file_descriptor, temp_path = tempfile.mkstemp(prefix="mail_attach_", suffix=f"_{filename}")
            
            try:
                with os.fdopen(temp_file_descriptor, 'wb') as temp_file:
                    temp_file.write(payload_bytes)
                    
                # 4. Open the temporary file.
                #    Fire-and-forget: xdg-open does not return until the viewer
                #    exits under some handlers, so waiting on it (with or without
                #    a timeout) either freezes the editor or kills the viewer.
                subprocess.Popen(["xdg-open", temp_path])
                
            finally:
                # Delete the temporary file immediately after the command starts
                # os.remove(temp_path)
                pass

        except Exception as e:
            display_error(self, "Failed to open attachment", f"Failed to open attachment:\n{e}")


    def _get_selected_identity_drafts_path(self):
        """Helper to get the drafts path for the currently selected identity."""
        headers = self.headers_widget.get_header_values()
        from_header = headers.get('From', '')
        selected_email = email.utils.parseaddr(from_header)[1]
        
        identities = config.get_identities()
        for identity in identities:
            if identity.get('email') == selected_email:
                drafts_path_str = identity.get('drafts', "~/.local/share/kubux-mail-client/mail/drafts")
                return Path(drafts_path_str).expanduser()
            
        # Fallback to the default if no match is found
        return Path("~/.local/share/kubux-mail-client/mail/drafts").expanduser()

    def _encode_header_value(self, value):
        """RFC 2047 encode non-ASCII display names in address headers."""
        encoded_parts = []
        for display_name, addr_spec in email.utils.getaddresses([value]):
            if not addr_spec:
                # Unparseable fragment — keep it as-is rather than dropping it
                if display_name:
                    encoded_parts.append(display_name)
                continue
            if display_name:
                if any(ord(c) > 127 for c in display_name):
                    encoded_name = Header(display_name, 'utf-8').encode()
                    encoded_parts.append(f'"{encoded_name}" <{addr_spec}>')
                else:
                    encoded_parts.append(f'"{display_name}" <{addr_spec}>')
            else:
                encoded_parts.append(addr_spec)
        return ", ".join(encoded_parts)

    def _save_draft_in_new_file(self):
        try:
            drafts_dir = self._get_selected_identity_drafts_path()
            drafts_dir.mkdir(parents=True, exist_ok=True)
            
            # Create a unique filename with a timestamp and a random component
            timestamp_str = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
            random_component = secrets.token_hex(16)
            new_draft_filename = f"{timestamp_str}-{random_component}.eml"
            new_draft_path = ( drafts_dir / new_draft_filename ).expanduser()

            # Build the body/attachment MIME structure WITHOUT setting
            # address headers on it — they'd get mangled by as_bytes()
            if self.attachments:
                body_part = MIMEMultipart()
                text_part = MIMEText(self.body_edit.toPlainText(), 'plain', 'utf-8')
                body_part.attach(text_part)
                for part in self.attachments:
                    body_part.attach(part)
            else:
                body_part = email.message.EmailMessage()
                body_part.set_content(self.body_edit.toPlainText(), 'plain', 'utf-8')

            # Gather all headers as raw strings from the widget
            headers = self.headers_widget.get_header_values()

            # Add In-Reply-To / References from the original draft
            if self.draft_message:
                in_reply_to = self.draft_message.get('In-Reply-To')
                if in_reply_to:
                    headers['In-Reply-To'] = in_reply_to
                references = self.draft_message.get('References')
                if references:
                    headers['References'] = references

            # Generate Message-ID.  message_id_loc already includes the
            # leading '<' (it comes from email.utils.make_msgid() or from
            # splitting an existing Message-ID on '@'), so do NOT wrap it
            # in another '<' here — doing so would produce a doubled
            # opening bracket like '<<...>', which notmuch then stores
            # with a mismatched id and the viewer cannot find the tags.
            from_address = email.utils.parseaddr(headers.get('From', ''))[1]
            domain = from_address.split('@')[1] if '@' in from_address else 'local.machine'
            headers['Message-ID'] = f"{self.message_id_loc}@{domain}>"

            # Write headers, RFC 2047-encoding non-ASCII display names,
            # then append the MIME body bytes
            address_headers = {'to', 'cc', 'bcc', 'from', 'reply-to'}
            with open(new_draft_path, 'wb') as tmp_file:
                for header_name, value in headers.items():
                    if header_name.lower() in address_headers:
                        value = self._encode_header_value(value)
                    elif any(ord(c) > 127 for c in value):
                        value = Header(value, 'utf-8').encode()
                    line = f"{header_name}: {value}\r\n"
                    tmp_file.write(line.encode('utf-8'))
                tmp_file.write(body_part.as_bytes())

            return new_draft_path

        except Exception as e:
            display_error(self, "Draft Creation Error", f"Failed to save draft file:\n{e}")
            return None

    def _save_draft(self):
        new_file_path = self._save_draft_in_new_file()
        if new_file_path: 
            if os.path.exists(new_file_path):
                if self.mail_file_path and self.mail_file_path.parent == new_file_path.parent:
                    shutil.move(new_file_path, self.mail_file_path)
                else:
                    if self.mail_file_path and self.mail_file_path.exists():
                        os.remove(self.mail_file_path)
                    self.mail_file_path = new_file_path
                    logging.info(f"Draft saved to {self.mail_file_path}")
            return self.mail_file_path
        else:
            return None

    def save_message(self):
        if self._save_draft():
            self.close()

    def clone_message(self):
        new_file_path = self._save_draft_in_new_file()
        if new_file_path:
            run( str(new_file_path), True )
            
    def send_message(self):
        if not self._save_draft():
            return
        try:
            send_mail_path = Path(__file__).parent / "send-mail"
            if not send_mail_path.exists():
                display_error(self, "Error", f"Could not find send mail script at {send_mail_path}")
                return

            result = subprocess.run(
                [str(send_mail_path), str(self.mail_file_path)],
                check=False,
                capture_output=True,
                text=True
            )
            if result.returncode == 0:
                self.close()
            else:
                display_error(
                    self,
                    "Send Error",
                    f"Mail failed to send (Exit Code: {result.returncode}). Please review the message."
                    + send_failure_reason(result.stderr)
                )

        except Exception as e:
            display_error(self, "Send Error", f"Failed to send mail: {e}")

    def discard_draft(self):
        if self.mail_file_path and self.mail_file_path.exists():
            try:
                os.remove(self.mail_file_path)
            except Exception as e:
                logging.error(f"Failed to delete draft file: {e}")
                display_error(self, "Discard Error", f"Failed to delete draft file:\n{e}")
                return
            
        self.close()

# --- Main Entry Point ---

def run ( args_mail_file, args_change_id = False ):
    editor = MailEditor( mail_file_path = args_mail_file, change_id = args_change_id )
    show_window( editor )


def main():
    parser = argparse.ArgumentParser(description="Edit a pre-drafted email.")
    parser.add_argument("--mail-file", required=True, help="The full path to the mail file containing the pre-drafted email.")
    parser.add_argument("--change-id", action='store_true')
    args = parser.parse_args()
    run_gui_app( run, args.mail_file, args.change_id )

if __name__ == "__main__":
    main()

# end of file
