"""SQL editor tab: write a script, run it, see each statement's results, save it as a named query."""
import html
import time

from PyQt6.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QInputDialog, QLabel, QMessageBox, QSplitter, QTabWidget, QTextEdit, QToolBar,
    QToolButton, QVBoxLayout, QWidget,
)

from . import db, icons, saved_queries, sql_format
from .config import ConnectionConfig
from .result_view import EditableResultModel, ResultModel, ResultView
from .worker import run_async


class QueryTab(QWidget):
    saved = pyqtSignal(object, str, str)  # (tab, previous database or "", previous name or "")
    modified_changed = pyqtSignal(bool)

    def __init__(self, cfg: ConnectionConfig, database: str | None, status_callback, query_name=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.conn = None
        self.busy = False
        self.closed = False
        self.status = status_callback
        # While a query runs, the info bar shows how long it has been running.
        self.run_started = None
        self.run_timer = QTimer(self)
        self.run_timer.setInterval(1000)
        self.run_timer.timeout.connect(self._show_running_time)
        self.initial_database = database
        # A saved query belongs to one database; query_name is None until the query is saved.
        self.query_db = database if query_name else None
        self.query_name = query_name

        toolbar = QToolBar()
        toolbar.setIconSize(QSize(16, 16))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        conn_label = QLabel()
        conn_label.setPixmap(icons.icon("connection").pixmap(16, 16))
        conn_label.setContentsMargins(4, 0, 4, 0)
        toolbar.addWidget(conn_label)
        name_label = QLabel(cfg.name)
        name_label.setContentsMargins(0, 0, 10, 0)
        toolbar.addWidget(name_label)
        self.db_combo = QComboBox()
        self.db_combo.setMinimumWidth(180)
        self.db_combo.activated.connect(self._use_database)
        toolbar.addWidget(self.db_combo)
        toolbar.addSeparator()
        self.save_action = QAction(icons.icon("save"), "Save", self)
        self.save_action.setToolTip("Save this query (Ctrl+S)")
        self.save_action.setShortcut(QKeySequence("Ctrl+S"))
        self.save_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.save_action.triggered.connect(lambda: self.save())
        self.addAction(self.save_action)
        toolbar.addAction(self.save_action)
        self.save_as_action = QAction("Save As…", self)
        self.save_as_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.save_as_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.save_as_action.triggered.connect(lambda: self.save(save_as=True))
        self.addAction(self.save_as_action)
        toolbar.addAction(self.save_as_action)
        toolbar.addSeparator()
        self.run_action = QAction(icons.icon("run"), "Run", self)
        self.run_action.setToolTip("Run all, or only the selected text (Ctrl+Enter / F5)")
        self.run_action.setShortcuts([QKeySequence("Ctrl+Return"), QKeySequence("F5")])
        self.run_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.run_action.triggered.connect(self.run)
        self.addAction(self.run_action)
        toolbar.addAction(self.run_action)
        self.stop_action = QAction(icons.icon("stop"), "Stop", self)
        self.stop_action.setEnabled(False)
        self.stop_action.triggered.connect(self.stop)
        toolbar.addAction(self.stop_action)
        toolbar.addSeparator()
        self.beautify_action = QAction(icons.icon("beautify"), "Beautify SQL", self)
        self.beautify_action.setToolTip("Format the SQL, or only the selected text (Ctrl+Shift+F)")
        self.beautify_action.setShortcut(QKeySequence("Ctrl+Shift+F"))
        self.beautify_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.beautify_action.triggered.connect(self.beautify)
        self.addAction(self.beautify_action)
        toolbar.addAction(self.beautify_action)
        toolbar.addSeparator()
        self.export_action = toolbar.addAction(icons.icon("export"), "Export Result", self._export_current)

        from .sql_editor import SqlEditor  # local import keeps module load light
        self.editor = SqlEditor()
        if query_name:
            self.editor.setPlainText(saved_queries.load(cfg.id, database, query_name))
            self.editor.document().setModified(False)
        self.editor.document().modificationChanged.connect(self.modified_changed.emit)
        self.editor.menu_actions = [self.run_action, self.beautify_action]
        self.results = QTabWidget()
        self.results.setObjectName("subTabs")
        self.results.setDocumentMode(True)
        self.messages = QTextEdit()
        self.messages.setReadOnly(True)
        self.messages.document().setDocumentMargin(8)
        self.results.addTab(self.messages, "Message")
        self.results.currentChanged.connect(self._update_result_info)
        self.results.currentChanged.connect(lambda: self._update_edit_actions())
        # Bottom bar: record buttons for editing the shown result, then its query time,
        # record count and current record.
        bottom = QFrame()
        bottom.setObjectName("bottomBar")
        bar = QHBoxLayout(bottom)
        bar.setContentsMargins(4, 2, 8, 2)
        bar.setSpacing(1)
        self.a_add = self._action("add", "Add Row", self.add_row, "Add record")
        self.a_delete = self._action("remove", "Delete Row", self.delete_rows, "Delete record")
        self.a_apply = self._action("apply", "Apply Changes", self.apply_changes, "Apply changes to the table")
        self.a_discard = self._action("discard", "Discard Changes", self.discard_changes, "Discard changes")
        self.a_null = self._action("set_null", "Set NULL", self.set_null)
        for a in (self.a_add, self.a_delete, self.a_apply, self.a_discard):
            b = QToolButton()
            b.setDefaultAction(a)
            b.setAutoRaise(True)
            b.setIconSize(QSize(16, 16))
            bar.addWidget(b)
        bar.addStretch(1)
        self.result_info = QLabel()
        self.result_info.setObjectName("muted")
        bar.addWidget(self.result_info)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setHandleWidth(1)
        splitter.addWidget(self.editor)
        splitter.addWidget(self.results)
        splitter.setSizes([300, 300])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(toolbar)
        layout.addWidget(splitter, 1)
        layout.addWidget(bottom)
        self._update_edit_actions()

        self._set_busy(True)
        run_async(self._open, database, on_done=self._opened, on_error=self._failed)

    # connection setup -------------------------------------------------
    def _open(self, database):
        conn = db.connect(self.cfg, database)
        return conn, db.list_databases(conn), db.current_database(conn)

    def _opened(self, result):
        self.conn, databases, current = result
        self.db_combo.addItem("(none)", None)
        for name in databases:
            self.db_combo.addItem(name, name)
        idx = self.db_combo.findData(current)
        self.db_combo.setCurrentIndex(max(idx, 0))
        self._log(f"Connected to {html.escape(self.cfg.name)}.", "gray")
        self._set_busy(False)
        self.editor.setFocus()

    def _failed(self, err):
        if self.closed:
            return
        self._log(f"Error: {html.escape(str(err))}", "#c62828")
        self._set_busy(False)

    def _use_database(self):
        name = self.db_combo.currentData()
        if not self.conn or self.busy or not name:
            return
        self._set_busy(True)
        run_async(db.execute, self.conn, f"USE {db.quote_ident(name)}",
                  on_done=lambda _: self._set_busy(False), on_error=self._failed)

    # running ------------------------------------------------------------
    def run(self):
        sql = self.editor.sql_to_run().strip()
        if not sql or self.busy:
            return
        if self.conn is None:
            self._log("Not connected.", "#c62828")
            return
        if self.has_unsaved_changes() and QMessageBox.question(
                self, "Unsaved changes", "The results have unsaved changes. Discard them and run the query?") \
                != QMessageBox.StandardButton.Yes:
            return
        while self.results.count() > 1:
            self.results.removeTab(1)
        self.messages.clear()
        self._set_busy(True)
        self.status("Running…")
        self.run_started = time.monotonic()
        self._show_running_time()
        self.run_timer.start()
        run_async(self._run_script, sql, on_done=self._show_results, on_error=self._failed)

    def _show_running_time(self):
        seconds = int(time.monotonic() - self.run_started)
        h, rest = divmod(seconds, 3600)
        elapsed = f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"
        self.result_info.setText(f"Running… {elapsed}")

    def _run_script(self, sql):
        """Run the script, then look up the primary key of each result's table, to allow editing its rows."""
        results = db.run_script(self.conn, sql)
        keys = {}
        for rs in results:
            if isinstance(rs, db.ResultSet) and rs.source:
                table = rs.source[:2]
                if table not in keys:
                    try:
                        keys[table] = db.primary_key(self.conn, *table)
                    except Exception:  # noqa: BLE001 - without a key the result is just read only
                        keys[table] = []
                rs.primary_key = keys[table]
        return results

    def stop(self):
        if not self.busy or self.conn is None:
            return
        run_async(self._kill_query, self.conn.thread_id(), on_error=self._failed)

    def _kill_query(self, thread_id):
        """Cancel the statement running on our connection, from a second connection."""
        c = db.connect(self.cfg)
        try:
            db.execute(c, f"KILL QUERY {int(thread_id)}")
        finally:
            c.close()

    def _show_results(self, results):
        if self.closed:
            return
        self._set_busy(False)
        grids = 0
        total = 0.0
        for rs in results:
            short = html.escape(" ".join(rs.statement.split())[:200])
            if isinstance(rs, Exception):
                self._log(f"<b>{short}</b><br>Error: {html.escape(str(rs))}", "#c62828")
                self.results.setCurrentIndex(0)
                self.status("Query failed")
                return
            total += rs.elapsed
            if rs.columns is not None:
                grids += 1
                view = self._result_view(rs)
                view.query_info = (rs.elapsed, rs.rowcount, rs.truncated)
                view.selectionModel().currentChanged.connect(self._update_result_info)
                view.selectionModel().selectionChanged.connect(self._update_result_info)
                count = f"{rs.rowcount:,}" + ("+" if rs.truncated else "")
                ms = rs.elapsed * 1000
                took = f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.2f} s"
                index = self.results.addTab(view, f"Result {grids}")
                tip = f"{count} row(s) returned in {ms:.1f} ms"
                if view.edit_target:
                    tip += f"\nEditable: changes are saved to {view.edit_target[3]}"
                self.results.setTabToolTip(index, tip)
                note = f"{rs.rowcount} row(s) returned"
                if rs.truncated:
                    note += f" (limited to first {db.MAX_FETCH_ROWS})"
            else:
                note = f"{rs.rowcount} row(s) affected"
            self._log(f"<b>{short}</b><br>{note} — {rs.elapsed * 1000:.1f} ms")
        if grids:
            self.results.setCurrentIndex(1)
        self.status(f"{len(results)} statement(s) executed in {total * 1000:.1f} ms")
        # The script may have switched databases with USE.
        run_async(db.current_database, self.conn, on_done=self._sync_db_combo)

    def _result_view(self, rs):
        """A grid for one result; editable when its rows come from one table and include the primary key."""
        view = ResultView()
        view.edit_target = None
        names, key = (rs.source[2] if rs.source else None), rs.primary_key
        if names and key and all(k in names for k in key):
            database, table = rs.source[:2]
            model = EditableResultModel(view)
            model.set_data(rs.columns, rs.rows, rs.types)
            model.editable = True
            model.read_only_columns = {i for i, n in enumerate(names) if n is None}
            view.edit_target = (f"{db.quote_ident(database)}.{db.quote_ident(table)}", key, names,
                                f"{database}.{table}")
            for signal in (model.dataChanged, model.layoutChanged, model.rowsInserted, model.rowsRemoved,
                           model.modelReset):
                signal.connect(self._update_edit_actions)
            view.extra_actions += [self.a_null, self.a_add, self.a_delete]
        else:
            model = ResultModel(rs.columns, rs.rows, view, rs.types)
        view.setModel(model)
        view.fit_columns()
        return view

    def _edit_view(self):
        """The shown result grid if it can be edited, else None."""
        view = self.results.currentWidget()
        return view if isinstance(view, ResultView) and getattr(view, "edit_target", None) else None

    def _update_edit_actions(self, *_):
        view = self._edit_view()
        editable = view is not None and not self.busy
        changes = editable and view.model().has_changes()
        for a in (self.a_add, self.a_delete, self.a_null):
            a.setEnabled(editable)
        self.a_apply.setEnabled(changes)
        self.a_discard.setEnabled(changes)
        tab = self.results.currentIndex()
        if tab > 0:
            title = self.results.tabText(tab).rstrip(" *")
            self.results.setTabText(tab, title + (" *" if changes else ""))

    def has_unsaved_changes(self):
        return any(isinstance(w, ResultView) and getattr(w, "edit_target", None) and w.model().has_changes()
                   for w in (self.results.widget(i) for i in range(1, self.results.count())))

    def add_row(self):
        view = self._edit_view()
        if view:
            row = view.model().add_row()
            view.scrollToBottom()
            view.setCurrentIndex(view.model().index(row, 0))
            view.setFocus()

    def delete_rows(self):
        view = self._edit_view()
        if view:
            view.model().toggle_delete(sorted({i.row() for i in view.selectedIndexes()}))

    def set_null(self):
        view = self._edit_view()
        if view:
            for idx in view.selectedIndexes():
                if view.model().flags(idx) & Qt.ItemFlag.ItemIsEditable:
                    view.model().set_cell(idx.row(), idx.column(), None)

    def discard_changes(self):
        view = self._edit_view()
        if not view:
            return
        model = view.model()
        model.remove_new_rows(sorted(model.new_rows))
        model.beginResetModel()
        model.rows = [list(r) for r in model.original]
        model.reset_changes()
        model.endResetModel()

    def apply_changes(self):
        view = self._edit_view()
        if not view or self.busy or not view.model().has_changes():
            return
        view.setFocus()  # commit an open cell editor
        model = view.model()
        table, key, names, label = view.edit_target
        try:
            statements = model.change_statements(table, key, names)
        except ValueError as e:
            QMessageBox.warning(self, "Cannot save", str(e))
            return
        conn = self.conn

        def apply():
            conn.ping(reconnect=True)
            conn.begin()
            new_ids = {}
            try:
                for sql, args, new_row in statements:
                    with conn.cursor() as cur:
                        cur.execute(sql, args)
                        if new_row is not None and cur.lastrowid:
                            new_ids[new_row] = cur.lastrowid
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return len(statements), new_ids

        def done(result):
            count, new_ids = result
            self._set_busy(False)
            # Show the AUTO_INCREMENT value the server gave each new row.
            if len(key) == 1:
                k = names.index(key[0])
                for r, new_id in new_ids.items():
                    if model.rows[r][k] is None:
                        model.rows[r][k] = new_id
            model.commit_changes()
            self._update_edit_actions()
            self.status(f"{count} change(s) saved to {label}")

        def failed(err):
            self._set_busy(False)
            QMessageBox.critical(self, "Save failed", f"No changes were saved.\n\n{err}")

        self._set_busy(True)
        run_async(apply, on_done=done, on_error=failed)

    def _action(self, icon, text, slot, tip=None):
        a = QAction(icons.icon(icon), text, self)
        a.setToolTip(tip or text)
        a.triggered.connect(slot)
        return a

    def _update_result_info(self, *_):
        view = self.results.currentWidget()
        if not isinstance(view, ResultView) or not hasattr(view, "query_info"):
            self.result_info.setText("")
            return
        elapsed, rowcount, truncated = view.query_info
        ms = elapsed * 1000
        took = f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.2f} s"
        total = f"{rowcount:,}" + ("+" if truncated else "")
        parts = [f"Query time: {took}", f"{total} record{'s' if rowcount != 1 else ''}"]
        current = view.currentIndex()
        if current.isValid():
            record = f"Record {current.row() + 1:,} of {total}"
            # From the selection ranges, not selectedIndexes(): Select All would build one index per cell.
            rows = set()
            for r in view.selectionModel().selection():
                rows.update(range(r.top(), r.bottom() + 1))
            selected = len(rows)
            if selected > 1:
                record += f" ({selected:,} selected)"
            parts.append(record)
        self.result_info.setText("   ·   ".join(parts))

    def _export_current(self):
        view = self.results.currentWidget()
        if not isinstance(view, ResultView):
            self.status("Select a result tab to export")
            return
        from .transfer_wizards import ExportWizard
        model = view.model()
        name = "query_result" if self.results.count() <= 2 else f"query_result_{self.results.currentIndex()}"
        ExportWizard(self.cfg, self.db_combo.currentData(), result=(model.columns, model.rows, name),
                     parent=self).exec()

    def _sync_db_combo(self, name):
        idx = self.db_combo.findData(name)
        if idx >= 0:
            self.db_combo.setCurrentIndex(idx)

    def _set_busy(self, busy):
        self.busy = busy
        if not busy and self.run_timer.isActive():
            self.run_timer.stop()
            self.result_info.setText("")
        self.run_action.setEnabled(not busy)
        self.stop_action.setEnabled(busy and self.conn is not None)
        self.db_combo.setEnabled(not busy)
        if hasattr(self, "a_apply"):
            self._update_edit_actions()

    def _log(self, text, color=None):
        style = f' style="color:{color}"' if color else ""
        self.messages.append(f"<div{style}>{text}</div><br>")

    def beautify(self):
        selection_only = self.editor.textCursor().hasSelection()
        sql = self.editor.sql_to_run()
        if not sql.strip():
            return
        try:
            formatted = sql_format.beautify(sql)
        except Exception as e:  # noqa: BLE001 - never lose the user's text over a formatting problem
            QMessageBox.warning(self, "Beautify SQL", str(e))
            return
        if formatted != sql:
            self.editor.replace_text(formatted, selection_only)
        self.status("SQL beautified" + (" (selection)" if selection_only else ""))

    # saving -------------------------------------------------------------
    def is_modified(self):
        doc = self.editor.document()
        return doc.isModified() and (self.query_name is not None or bool(self.editor.toPlainText().strip()))

    def _target_database(self, save_as):
        if self.query_db and not save_as:
            return self.query_db
        return self.db_combo.currentData() or (self.initial_database if self.conn is None else None) \
            or self.query_db

    def save(self, save_as=False):
        """Save the editor text as a named query of its database. Returns True when saved."""
        database = self._target_database(save_as)
        if not database:
            QMessageBox.information(self, "Save Query",
                                    "Choose a database in the toolbar first: saved queries belong to a database.")
            return False
        name = self.query_name
        if save_as or not name:
            while True:
                name, ok = QInputDialog.getText(self, "Save Query" if not save_as else "Save Query As",
                                                f"Query name (in {database}):", text=name or "Untitled")
                if not ok:
                    return False
                name = name.strip()
                error = saved_queries.validate_name(name)
                if error:
                    QMessageBox.warning(self, "Save Query", error)
                    continue
                if (database, name) != (self.query_db, self.query_name) \
                        and saved_queries.exists(self.cfg.id, database, name):
                    if QMessageBox.question(self, "Save Query", f"A query named “{name}” already exists in "
                                            f"{database}. Replace it?") != QMessageBox.StandardButton.Yes:
                        continue
                break
        try:
            saved_queries.save(self.cfg.id, database, name, self.editor.toPlainText())
        except OSError as e:
            QMessageBox.critical(self, "Save Query", f"Could not save the query:\n{e}")
            return False
        previous = (self.query_db or "", self.query_name or "")
        self.query_db, self.query_name = database, name
        self.editor.document().setModified(False)
        self.status(f"Saved query {name} in {database}")
        self.saved.emit(self, *previous)
        return True

    def confirm_close(self):
        """Ask to save unsaved edits before the tab closes. Returns False to keep the tab open."""
        if self.has_unsaved_changes() and QMessageBox.question(
                self, "Unsaved changes", "The results have unsaved changes. Discard them?") \
                != QMessageBox.StandardButton.Yes:
            return False
        if not self.is_modified():
            return True
        what = f"the query “{self.query_name}”" if self.query_name else "this new query"
        answer = QMessageBox.question(
            self, "Save Query", f"Do you want to save the changes to {what}?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        return answer == QMessageBox.StandardButton.Discard

    def close_connection(self):
        self.closed = True
        self.run_timer.stop()
        if self.conn and self.busy:
            # Closing the connection does not stop a running query: the server would keep running it,
            # possibly for hours. Cancel it first; a short wait for the connection is acceptable here.
            try:
                self._kill_query(self.conn.thread_id())
            except Exception:  # noqa: BLE001 - the connection is going away anyway
                pass
        if self.conn:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
