#!/usr/bin/env python3
"""
GitHub Explorer 3  -  manage GitHub like Windows Explorer.

Install:   pip install PyQt6 requests
Run:       python github_explorer.py
Login:     paste a CLASSIC token once (scopes: repo, delete_repo), or run `gh auth login`
           (GitHub CLI) and the app signs in automatically.

What you can do
  * Browse repos / folders / branches like Explorer (Back, Up, address bar, filter box)
  * Upload files or folders (button, or drag & drop - drop ON a folder to upload into it)
    and choose ANY destination: repo, branch and folder (with a folder picker)
  * Move / Copy items to another folder, branch or repo; Rename files AND folders
  * Download files/folders/whole repo as ZIP, Clone to PC
  * Preview panel: text, images, folders, repo info; edit text files and save (commit)
  * History (commits) of a file or of the whole branch
  * Share: copy link / clone URL / invite collaborator / open in browser
  * Repository: Public<->Private, Fork, Star, Rename, New branch, Delete
  * Animated progress bar with Cancel for every long job

Shortcuts: F5 refresh | F2 rename | Del delete | Backspace up | Alt+Left back
           Ctrl+U upload | Alt+P preview panel
"""
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from PyQt6.QtCore import QRectF, QSettings, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import (QAction, QBrush, QColor, QFontDatabase, QGradient, QGuiApplication,
                         QKeySequence, QLinearGradient, QPainter, QPixmap, QShortcut)
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QRadioButton, QScrollArea, QSplitter, QStackedWidget, QStyle,
    QToolBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

APP = "GitHub Explorer"
UR = Qt.ItemDataRole.UserRole
IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".svg"}
MAX_TEXT_PREVIEW = 512 * 1024
MAX_IMG_PREVIEW = 8 * 1024 * 1024
MAX_UPLOAD = 50 * 1024 * 1024


# ----------------------------------------------------------------- API layer
class GitHubError(Exception):
    pass


class Cancelled(Exception):
    pass


class ProgressBody(io.BytesIO):
    """Request body that reports how many bytes were sent (real upload progress)."""

    def __init__(self, data, cb=None):
        super().__init__(data)
        self.total = len(data)
        self.cb = cb

    def __len__(self):
        return self.total

    def read(self, n=-1):
        chunk = super().read(n)
        if self.cb and chunk:
            self.cb(self.tell(), self.total)   # may raise Cancelled
        return chunk


NET_HELP = ("Network problem: the connection to GitHub dropped or timed out while sending data.\n"
            "Large files (images, ZIPs, PDFs) often fail on a slow or unstable internet connection.\n"
            "Try: a smaller file, another network / disable VPN, or More > Test connection.")


class API:
    BASE = "https://api.github.com"
    NET_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                  requests.exceptions.ChunkedEncodingError)

    def __init__(self, token):
        self.token = token
        self.timeout = (15, 60)    # (connect, read/write) seconds per attempt
        self.s = requests.Session()
        # urllib3 only retries harmless GETs; uploads are retried by req() with clear messages
        retry = Retry(total=None, connect=2, read=0, status=2, backoff_factor=0.6,
                      status_forcelist=(502, 503, 504), allowed_methods=frozenset(["GET", "HEAD"]))
        self.s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8))
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def req(self, method, path, ok=(200, 201, 204), body=None, ctype="application/json",
            progress=None, notify=None, tries=None, **kw):
        """body = raw bytes to send (with progress callback); tries = attempts on network errors."""
        url = path if path.startswith("http") else self.BASE + path
        attempts = tries or (3 if method in ("GET", "PUT", "DELETE", "PATCH", "HEAD") else 1)
        for attempt in range(1, attempts + 1):
            if body is not None:
                kw["data"] = ProgressBody(body, progress)       # fresh body for every attempt
                kw["headers"] = dict(kw.get("headers") or {}, **{"Content-Type": ctype})
            try:
                r = self.s.request(method, url, timeout=self.timeout, **kw)
                break
            except self.NET_ERRORS as e:
                if attempt >= attempts:
                    raise GitHubError(f"{NET_HELP}\n\nDetails: {str(e)[:220]}") from None
                if notify:
                    notify(f"Connection problem - retrying ({attempt}/{attempts - 1})...")
                time.sleep(1.5 * attempt)
        if r.status_code not in ok:
            try:
                msg = r.json().get("message", r.text)
            except Exception:
                msg = r.text
            hint = ""
            if r.status_code in (401, 403) and "token" in msg.lower():
                hint = ("\n\nYour token lacks permission for this action.\n"
                        "Easiest fix: use a CLASSIC token with scopes 'repo' + 'delete_repo'\n"
                        "(github.com/settings/tokens > Generate new token (classic)),\n"
                        "then use More > Change Token.")
            elif r.status_code == 404:
                hint = "\n\n(404 can also mean the token cannot see this repository.)"
            rid = r.headers.get("X-GitHub-Request-Id", "?")
            raise GitHubError(f"{r.status_code}: {msg}{hint}\n\n[{method} {url} | request id {rid}]")
        return r

    def paged(self, path, params=None):
        out, page = [], 1
        while True:
            p = dict(params or {}, per_page=100, page=page)
            data = self.req("GET", path, params=p).json()
            out += data
            if len(data) < 100:
                return out
            page += 1

    # ---- user / repos
    def me(self):
        return self.req("GET", "/user").json()

    def my_repos(self):
        return self.paged("/user/repos", {"affiliation": "owner,collaborator,organization_member",
                                          "sort": "updated"})

    def starred(self):
        return self.paged("/user/starred")

    def create_repo(self, name, desc, private, readme):
        return self.req("POST", "/user/repos", json={
            "name": name, "description": desc, "private": private, "auto_init": readme}).json()

    def update_repo(self, full, **fields):
        return self.req("PATCH", f"/repos/{full}", json=fields).json()

    def delete_repo(self, full):
        self.req("DELETE", f"/repos/{full}")

    def fork(self, full):
        return self.req("POST", f"/repos/{full}/forks", ok=(200, 201, 202)).json()

    def star(self, full, on=True):
        self.req("PUT" if on else "DELETE", f"/user/starred/{full}")

    def branches(self, full):
        return [b["name"] for b in self.paged(f"/repos/{full}/branches")]

    def create_branch(self, full, name, from_branch):
        sha = self.req("GET", f"/repos/{full}/git/ref/heads/{quote(from_branch, safe='/')}"
                       ).json()["object"]["sha"]
        self.req("POST", f"/repos/{full}/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})

    def commits(self, full, branch, path=None, limit=50):
        params = {"sha": branch, "per_page": limit}
        if path:
            params["path"] = path
        return self.req("GET", f"/repos/{full}/commits", params=params).json()

    def invite(self, full, user, perm):
        self.req("PUT", f"/repos/{full}/collaborators/{user}", json={"permission": perm},
                 ok=(200, 201, 204))

    def download_zip(self, full, ref, dest, log):
        r = self.s.get(f"{self.BASE}/repos/{full}/zipball/{quote(ref, safe='/')}",
                       stream=True, timeout=(10, 120))
        if r.status_code != 200:
            raise GitHubError(f"{r.status_code}: {r.text[:200]}")
        total, done = int(r.headers.get("Content-Length", 0) or 0), 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(65536):
                f.write(chunk)
                done += len(chunk)
                log(f"Downloading ZIP: {human(done)}", done * 100 // total if total else -1)

    # ---- contents
    @staticmethod
    def cpath(full, path):
        path = "/".join(p for p in path.replace("\\", "/").split("/") if p)
        return f"/repos/{full}/contents/{quote(path, safe='/')}" if path else f"/repos/{full}/contents"

    def list_dir(self, full, path, ref):
        r = self.req("GET", self.cpath(full, path), ok=(200, 404), params={"ref": ref})
        if r.status_code == 404:
            return []
        d = r.json()
        return d if isinstance(d, list) else [d]

    def file_bytes(self, full, path, ref):
        r = self.req("GET", self.cpath(full, path), params={"ref": ref},
                     headers={"Accept": "application/vnd.github.raw+json"})
        return r.content

    def sha_of(self, full, path, ref):
        r = self.req("GET", self.cpath(full, path), ok=(200, 404), params={"ref": ref})
        if r.status_code == 200 and isinstance(r.json(), dict):
            return r.json().get("sha")
        return None

    def put_file(self, full, path, data, msg, branch, progress=None, notify=None):
        body = {"message": msg, "content": base64.b64encode(data).decode(), "branch": branch}
        sha = self.sha_of(full, path, branch)
        if sha:
            body["sha"] = sha
        self.req("PUT", self.cpath(full, path), body=json.dumps(body).encode(),
                 progress=progress, notify=notify)

    def speed_test(self, log, size=300 * 1024):
        """Measure reachability and upload speed to GitHub (uses the Markdown endpoint)."""
        t0 = time.monotonic()
        self.req("GET", "/rate_limit")
        ping = (time.monotonic() - t0) * 1000
        log("Testing upload speed...", 0)
        t0 = time.monotonic()
        self.req("POST", "/markdown/raw", body=b"a" * size, ctype="text/x-markdown", tries=2,
                 progress=lambda s, t: log("Testing upload speed...", s * 100 // t))
        secs = max(time.monotonic() - t0, 0.001)
        speed = size / secs / 1024
        verdict = ("Good." if speed > 150 else
                   "Slow - big files (images, ZIPs) may time out." if speed > 30 else
                   "Very slow - uploads of anything big will probably fail.")
        return (f"Connection to GitHub: OK ({ping:.0f} ms)\n"
                f"Upload: {human(size)} in {secs:.1f} s  =  {speed:.0f} KB/s\n\n{verdict}")

    def delete_file(self, full, item, branch, msg):
        self.req("DELETE", self.cpath(full, item["path"]),
                 json={"message": msg, "sha": item["sha"], "branch": branch})

    def commit_files(self, full, files, msg, branch):
        """Fallback uploader (Git Data API): all files in ONE commit.
        files = {repo_path: bytes}. Repo must already have at least one commit."""
        ref = self.req("GET", f"/repos/{full}/git/ref/heads/{quote(branch, safe='/')}").json()
        parent = ref["object"]["sha"]
        base_tree = self.req("GET", f"/repos/{full}/git/commits/{parent}").json()["tree"]["sha"]
        entries = []
        for path, data in files.items():
            blob = self.req("POST", f"/repos/{full}/git/blobs", tries=3, json={
                "content": base64.b64encode(data).decode(), "encoding": "base64"}).json()
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = self.req("POST", f"/repos/{full}/git/trees",
                        json={"base_tree": base_tree, "tree": entries}).json()
        commit = self.req("POST", f"/repos/{full}/git/commits", json={
            "message": msg, "tree": tree["sha"], "parents": [parent]}).json()
        self.req("PATCH", f"/repos/{full}/git/refs/heads/{quote(branch, safe='/')}",
                 json={"sha": commit["sha"]})

    def flatten(self, full, item, ref, rel=None, out=None):
        """Expand a file/folder into [(file_item, relative_path)]."""
        out = [] if out is None else out
        rel = item["name"] if rel is None else rel
        if item["type"] == "dir":
            for sub in self.list_dir(full, item["path"], ref):
                self.flatten(full, sub, ref, f"{rel}/{sub['name']}", out)
        elif item["type"] == "file":
            out.append((item, rel))
        return out

    def delete_items(self, full, items, branch, msg, log):
        flat = []
        for it in items:
            self.flatten(full, it, branch, None, flat)
        for n, (f, rel) in enumerate(flat, 1):
            log(f"Deleting {rel}", (n - 1) * 100 // len(flat))
            self.delete_file(full, f, branch, msg)
        log("Done", 100)
        return len(flat)


# ------------------------------------------------------------------- helpers
class Worker(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    progress = pyqtSignal(str, int)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel = False

    def log(self, msg, pct=-1):
        if self.cancel:
            raise Cancelled()
        self.progress.emit(str(msg), int(pct))

    def run(self):
        try:
            self.done.emit(self.fn(self.log))
        except Cancelled:
            self.failed.emit("")
        except Exception as e:  # noqa
            self.failed.emit(str(e))


_BG = set()   # keeps background workers alive until they really finish


def run_bg(fn, on_done=None, on_fail=None):
    """Run fn(log) in a thread; callbacks run in the GUI thread. Safe if the caller is gone."""
    w = Worker(fn)
    _BG.add(w)

    def done(res):
        try:
            if on_done:
                on_done(res)
        except RuntimeError:
            pass

    def fail(msg):
        try:
            if on_fail and msg:
                on_fail(msg)
        except RuntimeError:
            pass

    def cleanup():
        _BG.discard(w)
        w.deleteLater()

    w.done.connect(done)
    w.failed.connect(fail)
    w.finished.connect(cleanup)
    w.start()
    return w


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


# ------------------------------------------------------------------- widgets
class ProgressStrip(QWidget):
    """Animated progress bar: moving shimmer; determinate (0-100) or indeterminate (-1)."""

    def __init__(self):
        super().__init__()
        self.value, self.text, self.phase, self.active = -1, "", 0.0, False
        self.setFixedHeight(22)
        self.setMinimumWidth(360)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.hide()

    def start(self, text="Working..."):
        self.text, self.value, self.active = text, -1, True
        QTimer.singleShot(300, self._show_if_active)   # avoid flicker for instant jobs

    def _show_if_active(self):
        if self.active and not self.isVisible():
            self.show()
            self.timer.start(33)

    def stop(self):
        self.active = False
        self.timer.stop()
        self.hide()

    def set(self, text, pct):
        self.text, self.value = text, pct
        self.update()

    def tick(self):
        self.phase = (self.phase + 0.025) % 1.0
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pal = self.palette()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        rad = r.height() / 2
        p.setPen(Qt.PenStyle.NoPen)
        groove = QColor(pal.text().color())
        groove.setAlpha(40)
        p.setBrush(groove)
        p.drawRoundedRect(r, rad, rad)
        accent = pal.highlight().color()
        if self.value >= 0:
            fill = QRectF(r.left(), r.top(), r.width() * max(0, min(100, self.value)) / 100.0, r.height())
        else:
            bw = r.width() * 0.3
            x = r.left() + (r.width() + bw) * self.phase - bw
            left, right = max(x, r.left()), min(x + bw, r.right())
            fill = QRectF(left, r.top(), max(0.0, right - left), r.height())
        if fill.width() > 0:
            start = fill.left() - 80 + self.phase * 80
            g = QLinearGradient(start, 0, start + 80, 0)
            g.setSpread(QGradient.Spread.RepeatSpread)
            g.setColorAt(0, accent.lighter(135))
            g.setColorAt(0.5, accent)
            g.setColorAt(1, accent.lighter(135))
            p.setBrush(QBrush(g))
            p.drawRoundedRect(fill, rad, rad)
        label = self.text + (f"   {self.value}%" if self.value >= 0 else "")
        label = self.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle, int(r.width() - 16))
        p.setPen(pal.text().color())
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, label)
        if fill.width() > 0:
            p.setClipRect(fill)
            p.setPen(pal.highlightedText().color())
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, label)


class DropTree(QTreeWidget):
    filesDropped = pyqtSignal(list, object)   # (paths, target folder path or None)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if not paths:
            return
        target = None
        it = self.itemAt(e.position().toPoint())
        if it is not None:
            d = it.data(0, UR)
            if d and d.get("type") == "dir":
                target = d["path"]
        self.filesDropped.emit(paths, target)
        e.acceptProposedAction()


class NewRepoDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("New repository")
        self.name = QLineEdit()
        self.desc = QLineEdit()
        self.private = QCheckBox("Private (only you and people you invite can see it)")
        self.private.setChecked(True)
        self.readme = QCheckBox("Add a README file (recommended)")
        self.readme.setChecked(True)
        form = QFormLayout(self)
        form.addRow("Name:", self.name)
        form.addRow("Description:", self.desc)
        form.addRow(self.private)
        form.addRow(self.readme)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)


class FolderPicker(QDialog):
    """Pick a folder inside a repo (folders load when you expand them)."""

    def __init__(self, parent, api, full, branch, start=""):
        super().__init__(parent)
        self.api, self.full, self.branch = api, full, branch
        self.setWindowTitle("Choose destination folder")
        self.resize(460, 500)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel(f"{full}  ({branch})")
        st = self.style()
        self.ic = st.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        root = self._node("/  (repository root)", "")
        self.tree.addTopLevelItem(root)
        self.tree.itemExpanded.connect(self.load)
        self.tree.setCurrentItem(root)
        root.setExpanded(True)
        self.note = QLabel("Tip: you can also type a new folder name in the Folder box.")
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v = QVBoxLayout(self)
        v.addWidget(self.tree)
        v.addWidget(self.note)
        v.addWidget(bb)

    def _node(self, label, path):
        it = QTreeWidgetItem([label])
        it.setIcon(0, self.ic)
        it.setData(0, UR, path)
        it.setData(0, UR + 1, False)
        it.addChild(QTreeWidgetItem(["Loading..."]))
        return it

    def load(self, item):
        if item.data(0, UR + 1):
            return
        item.setData(0, UR + 1, True)
        path = item.data(0, UR)

        def done(items):
            item.takeChildren()
            for i in sorted(items, key=lambda x: x["name"].lower()):
                if i["type"] == "dir":
                    item.addChild(self._node(i["name"], i["path"]))

        def fail(msg):
            item.takeChildren()
            item.addChild(QTreeWidgetItem(["(could not load)"]))

        run_bg(lambda log: self.api.list_dir(self.full, path, self.branch), done, fail)

    @property
    def path(self):
        it = self.tree.currentItem()
        return it.data(0, UR) if it and it.data(0, UR) is not None else ""


class DestinationDialog(QDialog):
    """Choose repo + branch + folder (+ commit message, or Move/Copy)."""

    def __init__(self, parent, api, repos, repo, branch, path, title, names, mode="upload"):
        super().__init__(parent)
        self.api, self.mode = api, mode
        self.repos = {r["full_name"]: r for r in repos}
        self.setWindowTitle(title)
        self.setMinimumWidth(580)
        shown = ", ".join(names[:4]) + (f"  ... (+{len(names) - 4} more)" if len(names) > 4 else "")
        head = QLabel(f"{len(names)} item(s): {shown}")
        head.setTextFormat(Qt.TextFormat.PlainText)
        head.setWordWrap(True)

        self.repo_box = QComboBox()
        self.repo_box.addItems(sorted(self.repos))
        if repo in self.repos:
            self.repo_box.setCurrentText(repo)
        self.branch_box = QComboBox()
        self.branch_box.setEditable(True)
        self.branch_box.addItem(branch or self.repos[self.repo_box.currentText()]["default_branch"])
        self.path_edit = QLineEdit(path or "")
        self.path_edit.setPlaceholderText("(repository root)  -  type a folder, e.g. docs/images")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self.browse)
        prow = QHBoxLayout()
        prow.addWidget(self.path_edit, 1)
        prow.addWidget(browse)

        form = QFormLayout()
        form.addRow("Repository:", self.repo_box)
        form.addRow("Branch:", self.branch_box)
        form.addRow("Folder:", prow)
        if mode == "upload":
            self.msg = QLineEdit("Upload via GitHub Explorer")
            form.addRow("Commit message:", self.msg)
        else:
            self.rb_move = QRadioButton("Move (remove from the old place)")
            self.rb_copy = QRadioButton("Copy (keep the original)")
            self.rb_move.setChecked(True)
            form.addRow(self.rb_move)
            form.addRow(self.rb_copy)
        self.dest_lbl = QLabel()
        self.dest_lbl.setStyleSheet("font-weight: bold;")
        self.dest_lbl.setWordWrap(True)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.check_accept)
        bb.rejected.connect(self.reject)
        v = QVBoxLayout(self)
        v.addWidget(head)
        v.addLayout(form)
        v.addWidget(self.dest_lbl)
        v.addWidget(bb)

        self.repo_box.currentTextChanged.connect(self.repo_changed)
        self.branch_box.currentTextChanged.connect(self.refresh_label)
        self.path_edit.textChanged.connect(self.refresh_label)
        self.refresh_label()
        self.load_branches()

    # values
    @property
    def repo(self):
        return self.repo_box.currentText()

    @property
    def branch(self):
        return self.branch_box.currentText().strip()

    @property
    def path(self):
        return "/".join(p for p in self.path_edit.text().strip().replace("\\", "/").split("/") if p)

    @property
    def message(self):
        return (self.msg.text().strip() if self.mode == "upload" else "") or "Update via GitHub Explorer"

    @property
    def move(self):
        return self.mode == "move" and self.rb_move.isChecked()

    def refresh_label(self):
        self.dest_lbl.setText(f"Destination:  {self.repo}  /  {self.branch}  /  {self.path or '(root)'}")

    def repo_changed(self, name):
        self.branch_box.clear()
        if name in self.repos:
            self.branch_box.addItem(self.repos[name]["default_branch"])
        self.load_branches()

    def load_branches(self):
        name = self.repo

        def done(names):
            if name != self.repo:
                return
            cur = self.branch_box.currentText()
            self.branch_box.blockSignals(True)
            self.branch_box.clear()
            self.branch_box.addItems(names)
            self.branch_box.setCurrentText(cur if cur in names else (names[0] if names else cur))
            self.branch_box.blockSignals(False)
            self.refresh_label()

        run_bg(lambda log: self.api.branches(name), done)

    def browse(self):
        d = FolderPicker(self, self.api, self.repo, self.branch, self.path)
        if d.exec():
            self.path_edit.setText(d.path)

    def check_accept(self):
        if not self.branch:
            QMessageBox.warning(self, APP, "Choose a branch.")
        elif ".." in self.path.split("/"):
            QMessageBox.warning(self, APP, "Folder path cannot contain '..'.")
        else:
            self.accept()


class HistoryDialog(QDialog):
    def __init__(self, parent, api, full, branch, path):
        super().__init__(parent)
        self.setWindowTitle(f"History - {path or full}")
        self.resize(920, 520)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Date", "Author", "Message", "Commit"])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 140)
        self.tree.setColumnWidth(1, 150)
        self.tree.setColumnWidth(2, 460)
        self.tree.itemActivated.connect(lambda it, _c=0: webbrowser.open(it.data(0, UR)))
        self.info = QLabel("Loading...")
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        bb.accepted.connect(self.accept)
        hint = QLabel("Double-click a commit to open it on GitHub.")
        v = QVBoxLayout(self)
        v.addWidget(self.info)
        v.addWidget(self.tree, 1)
        v.addWidget(hint)
        v.addWidget(bb)
        run_bg(lambda log: api.commits(full, branch, path), self.fill,
               lambda m: self.info.setText(m))

    def fill(self, commits):
        self.info.setText(f"{len(commits)} commit(s) (latest 50)")
        for c in commits:
            cm = c["commit"]
            author = (c.get("author") or {}).get("login") or cm["author"]["name"]
            first = (cm.get("message") or "").splitlines()[0] if cm.get("message") else ""
            it = QTreeWidgetItem([cm["author"]["date"][:16].replace("T", " "), author, first, c["sha"][:7]])
            it.setData(0, UR, c["html_url"])
            self.tree.addTopLevelItem(it)


# -------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self, api, user=None):
        super().__init__()
        self.api, self.user = api, user
        self.repo = None          # dict of the selected repo
        self.repos = []           # my repos (for destination pickers)
        self.branch = None
        self.path = ""
        self.history = []         # back stack of paths
        self.workers = []
        self.items = []
        self.list_tok = 0
        self.pv_tok = 0
        self.cache = {}
        self.editing = False
        self.cur_file = None
        self.pv_pix = None
        self.pv_crlf = False
        self.setWindowTitle(APP)
        self.resize(1450, 800)
        st = self.style()
        SP = QStyle.StandardPixmap
        self.ic_dir = st.standardIcon(SP.SP_DirIcon)
        self.ic_file = st.standardIcon(SP.SP_FileIcon)
        self.ic_pub = st.standardIcon(SP.SP_DriveNetIcon)
        self.ic_priv = st.standardIcon(SP.SP_DialogCancelButton)
        self.build_ui()
        self.load_repos()

    # ================================================================== UI
    def act(self, text, fn, icon=None, tip=None):
        a = QAction(text, self)
        if icon is not None:
            a.setIcon(self.style().standardIcon(icon))
        a.setToolTip(tip or text)
        a.triggered.connect(lambda _=False: fn())
        return a

    def menu_button(self, text, icon, entries):
        btn = QPushButton(f" {text} ")
        btn.setIcon(self.style().standardIcon(icon))
        m = QMenu(btn)
        for e in entries:
            if e is None:
                m.addSeparator()
            else:
                m.addAction(e[0], e[1])
        btn.setMenu(m)
        return btn, m

    def build_ui(self):
        SP = QStyle.StandardPixmap
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setIconSize(QSize(24, 24))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.addToolBar(tb)
        A = self.act
        self.a_back = A("Back", self.go_back, SP.SP_ArrowBack, "Back (Alt+Left)")
        self.a_up = A("Up", self.go_up, SP.SP_ArrowUp, "Up one folder (Backspace)")
        self.a_refresh = A("Refresh", self.refresh_all, SP.SP_BrowserReload, "Refresh (F5)")
        self.a_refresh.setShortcut("F5")
        self.a_newrepo = A("New Repo", self.new_repo, SP.SP_FileDialogNewFolder)
        self.a_upload = A("Upload", self.upload_dialog, SP.SP_ArrowUp, "Upload files (Ctrl+U)")
        self.a_upload.setShortcut("Ctrl+U")
        self.a_upload_dir = A("Upload Folder", self.upload_folder_dialog, SP.SP_DirOpenIcon)
        self.a_download = A("Download", self.download_selected, SP.SP_ArrowDown)
        self.a_newfolder = A("New Folder", self.new_folder, SP.SP_FileDialogNewFolder)
        self.a_move = A("Move/Copy", self.move_copy, SP.SP_FileLinkIcon, "Move or copy to another folder / branch / repo")
        self.a_delete = A("Delete", self.delete_selected, SP.SP_TrashIcon, "Delete (Del)")
        self.a_history = A("History", self.show_history, SP.SP_FileDialogDetailedView,
                           "Commit history of the selected item (or the whole branch)")
        self.a_preview = A("Preview", self.toggle_preview, SP.SP_FileDialogContentsView, "Preview panel (Alt+P)")
        self.a_preview.setCheckable(True)
        self.a_preview.setChecked(True)
        self.a_preview.setShortcut("Alt+P")
        for a in (self.a_back, self.a_up, self.a_refresh):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_newrepo, self.a_upload, self.a_upload_dir, self.a_download, self.a_newfolder,
                  self.a_move, self.a_delete):
            tb.addAction(a)
        tb.addSeparator()
        tb.addAction(self.a_history)
        tb.addAction(self.a_preview)
        tb.addSeparator()
        share_btn, _ = self.menu_button("Share", SP.SP_MessageBoxInformation, [
            ("Copy link", self.copy_link), ("Copy clone URL", self.copy_clone_url),
            ("Invite collaborator...", self.invite), ("Open in browser", self.open_browser)])
        repo_btn, self.repo_menu = self.menu_button("Repository", SP.SP_ComputerIcon, [
            ("Make Public", lambda: self.set_visibility(False)),
            ("Make Private (hide)", lambda: self.set_visibility(True)),
            None,
            ("Fork (copy to my account)", self.fork_repo),
            ("Star / Unstar", self.toggle_star),
            ("Rename repository...", self.rename_repo),
            ("New branch...", self.new_branch),
            None,
            ("Download repository as ZIP...", self.download_zip),
            ("Clone to PC...", self.clone_repo),
            None,
            ("Delete repository...", self.delete_repo)])
        more_btn, _ = self.menu_button("More", SP.SP_FileDialogInfoView, [
            ("Test connection / upload speed", self.test_connection),
            ("Change Token (sign in again)", self.change_token),
            ("Keyboard shortcuts", self.show_shortcuts)])
        for b in (share_btn, repo_btn, more_btn):
            tb.addWidget(b)

        # address + filter + branch
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(6, 4, 6, 4)
        self.addr = QLineEdit()
        self.addr.setReadOnly(True)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter this folder...")
        self.filter.setClearButtonEnabled(True)
        self.filter.setMaximumWidth(220)
        self.filter.textChanged.connect(self.apply_filter)
        self.branch_box = QComboBox()
        self.branch_box.setMinimumWidth(140)
        self.branch_box.activated.connect(self.branch_changed)
        h.addWidget(QLabel("Location:"))
        h.addWidget(self.addr, 1)
        h.addWidget(self.filter)
        h.addWidget(QLabel("Branch:"))
        h.addWidget(self.branch_box)

        # left: repos
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Repositories")
        self.tree.itemClicked.connect(self.repo_clicked)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.repo_context)

        # middle: files
        self.files = DropTree()
        self.files.setHeaderLabels(["Name", "Size", "Type"])
        self.files.setRootIsDecorated(False)
        self.files.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.files.setColumnWidth(0, 360)
        self.files.itemActivated.connect(self.open_item)
        self.files.itemSelectionChanged.connect(self.schedule_preview)
        self.files.filesDropped.connect(lambda paths, dest: self.upload_paths(paths, dest))
        self.files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.files.customContextMenuRequested.connect(self.file_menu)
        ctx = Qt.ShortcutContext.WidgetWithChildrenShortcut
        for key, fn in (("Delete", self.delete_selected), ("Backspace", self.go_up),
                        ("Alt+Left", self.go_back), ("F2", self.rename_item)):
            QShortcut(QKeySequence(key), self.files, activated=fn, context=ctx)

        # right: preview
        self.pv_panel = self.build_preview()
        self.pv_timer = QTimer(self)
        self.pv_timer.setSingleShot(True)
        self.pv_timer.setInterval(250)
        self.pv_timer.timeout.connect(self.do_preview)

        self.split = QSplitter()
        self.split.addWidget(self.tree)
        self.split.addWidget(self.files)
        self.split.addWidget(self.pv_panel)
        self.split.setSizes([280, 700, 440])
        self.split.splitterMoved.connect(lambda *_: self.rescale_image())
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(bar)
        v.addWidget(self.split, 1)
        self.setCentralWidget(central)

        # status bar: animated progress + cancel
        self.strip = ProgressStrip()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.hide()
        self.btn_cancel.clicked.connect(self.cancel_all)
        self.statusBar().addPermanentWidget(self.strip)
        self.statusBar().addPermanentWidget(self.btn_cancel)
        self.statusBar().showMessage("Ready. Drag files from Windows Explorer into the file list "
                                     "(drop ON a folder to upload into it).")

    def build_preview(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)
        self.pv_title = QLabel("Preview")
        f = self.pv_title.font()
        f.setBold(True)
        f.setPointSize(f.pointSize() + 2)
        self.pv_title.setFont(f)
        self.pv_title.setWordWrap(True)
        self.pv_meta = QLabel("")
        self.pv_meta.setWordWrap(True)
        self.pv_meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.pv_stack = QStackedWidget()
        self.pv_msg = QLabel("")
        self.pv_msg.setWordWrap(True)
        self.pv_msg.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.pv_text = QPlainTextEdit()
        self.pv_text.setReadOnly(True)
        self.pv_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.pv_text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.pv_img = QLabel()
        self.pv_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pv_img_scroll = QScrollArea()
        self.pv_img_scroll.setWidget(self.pv_img)
        self.pv_img_scroll.setWidgetResizable(True)
        self.pv_dir = QTreeWidget()
        self.pv_dir.setHeaderLabels(["Name", "Size"])
        self.pv_dir.setRootIsDecorated(False)
        self.pv_dir.itemActivated.connect(self.pv_dir_open)
        for wd in (self.pv_msg, self.pv_text, self.pv_img_scroll, self.pv_dir):
            self.pv_stack.addWidget(wd)
        self.pv_edit = QPushButton("Edit")
        self.pv_edit.clicked.connect(self.edit_clicked)
        self.pv_discard = QPushButton("Discard")
        self.pv_discard.clicked.connect(self.discard_edit)
        self.pv_dl = QPushButton("Download")
        self.pv_dl.clicked.connect(self.download_selected)
        row = QHBoxLayout()
        for b in (self.pv_edit, self.pv_discard, self.pv_dl):
            row.addWidget(b)
        row.addStretch(1)
        self.pv_edit.hide()
        self.pv_discard.hide()
        v.addWidget(self.pv_title)
        v.addWidget(self.pv_meta)
        v.addWidget(self.pv_stack, 1)
        v.addLayout(row)
        self.pv_show("Preview", "", "Select a repository on the left.")
        return w

    def closeEvent(self, e):
        for w in list(self.workers) + list(_BG):
            w.cancel = True
        for w in list(self.workers) + list(_BG):
            w.wait(1500)
        super().closeEvent(e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.rescale_image()

    # ======================================================= background jobs
    def run(self, fn, on_done=None, busy="Working..."):
        w = Worker(fn)
        self.workers.append(w)
        self.strip.start(busy)
        self.statusBar().showMessage(busy)
        w.progress.connect(self.on_progress)

        def finished(res):
            self.statusBar().showMessage("Done.", 4000)
            if on_done:
                on_done(res)

        def failed(msg):
            if not msg:
                self.statusBar().showMessage("Cancelled.", 6000)
                if self.repo:
                    self.list_dir()
                return
            self.statusBar().showMessage("Error.", 4000)
            QMessageBox.warning(self, APP, msg)

        def cleanup():
            if w in self.workers:
                self.workers.remove(w)
            w.deleteLater()
            if not self.workers:
                self.strip.stop()
                self.btn_cancel.hide()

        w.done.connect(finished)
        w.failed.connect(failed)
        w.finished.connect(cleanup)
        w.start()

    def on_progress(self, msg, pct):
        self.strip.set(msg, pct)
        self.btn_cancel.show()

    def cancel_all(self):
        for w in self.workers:
            w.cancel = True
        self.statusBar().showMessage("Cancelling after the current file...")

    # ============================================================== repos
    def load_repos(self):
        def job(log):
            if not self.user:
                self.user = self.api.me()
            mine = self.api.my_repos()
            try:
                starred = self.api.starred()
            except GitHubError:
                starred = []   # fine-grained tokens without 'Starring' permission
            return mine, starred
        self.run(job, self.fill_repos, "Loading repositories...")

    def fill_repos(self, res):
        mine, starred = res
        self.repos = mine
        if self.user:
            self.setWindowTitle(f"{APP} - {self.user['login']}")
        try:  # token proved good: remember it
            QSettings("GitHubExplorer", "GitHubExplorer").setValue("token", self.api.token)
        except Exception:
            pass
        self.tree.clear()
        cur = self.repo["full_name"] if self.repo else None
        for title, repos in (("My Repositories", mine), ("Starred", starred)):
            root = QTreeWidgetItem([f"{title} ({len(repos)})"])
            root.setIcon(0, self.ic_dir)
            self.tree.addTopLevelItem(root)
            for r in repos:
                it = QTreeWidgetItem([r["full_name"]])
                it.setIcon(0, self.ic_priv if r["private"] else self.ic_pub)
                it.setToolTip(0, ("Private" if r["private"] else "Public") + " - " + (r.get("description") or ""))
                it.setData(0, UR, r)
                root.addChild(it)
                if title == "My Repositories" and r["full_name"] == cur:
                    self.tree.setCurrentItem(it)
            root.setExpanded(title == "My Repositories")

    def repo_context(self, pos):
        it = self.tree.itemAt(pos)
        if it is not None and it.data(0, UR):
            self.repo_clicked(it)
        self.repo_menu.exec(self.tree.viewport().mapToGlobal(pos))

    def repo_clicked(self, item):
        r = item.data(0, UR)
        if not r:
            return
        self.repo = r
        self.branch = r["default_branch"]
        self.path = ""
        self.history.clear()
        self.filter.clear()
        full = r["full_name"]
        run_bg(lambda log: self.api.branches(full),
               lambda names: self.fill_branches(full, names))
        self.list_dir()

    def fill_branches(self, full, names):
        if not self.repo or self.repo["full_name"] != full:
            return
        self.branch_box.clear()
        self.branch_box.addItems(names or [self.branch])
        if self.branch in names:
            self.branch_box.setCurrentText(self.branch)

    def branch_changed(self):
        self.branch = self.branch_box.currentText()
        self.path = ""
        self.history.clear()
        self.list_dir()

    def need_repo(self):
        if not self.repo:
            QMessageBox.information(self, APP, "Select a repository on the left first.")
            return False
        return True

    def refresh_all(self):
        self.cache.clear()
        self.load_repos()
        if self.repo:
            self.list_dir()

    # ============================================================ browsing
    def list_dir(self):
        if not self.repo:
            return
        full, br, path = self.repo["full_name"], self.branch, self.path
        self.addr.setText(f"{full} / {br} / {path}" if path else f"{full} / {br}")
        self.list_tok += 1
        tok = self.list_tok

        def done(items):
            if tok == self.list_tok:      # ignore stale answers
                self.fill_files(items)
        self.run(lambda log: self.api.list_dir(full, path, br), done, "Loading...")

    def fill_files(self, items):
        self.items = sorted(items, key=lambda i: (i["type"] != "dir", i["name"].lower()))
        self.files.clear()
        for i in self.items:
            isdir = i["type"] == "dir"
            ext = os.path.splitext(i["name"])[1][1:].upper()
            it = QTreeWidgetItem([i["name"], "" if isdir else human(i.get("size", 0)),
                                  "Folder" if isdir else (f"{ext} File" if ext else "File")])
            it.setIcon(0, self.ic_dir if isdir else self.ic_file)
            it.setData(0, UR, i)
            self.files.addTopLevelItem(it)
        self.apply_filter()
        if not self.items:
            self.statusBar().showMessage("This folder is empty. Drag files here to upload.")
        self.schedule_preview()

    def apply_filter(self):
        t = self.filter.text().strip().lower()
        for n in range(self.files.topLevelItemCount()):
            it = self.files.topLevelItem(n)
            it.setHidden(bool(t) and t not in it.text(0).lower())

    def navigate(self, path):
        self.history.append(self.path)
        self.path = path
        self.list_dir()

    def go_back(self):
        if self.history and not self.editing:
            self.path = self.history.pop()
            self.list_dir()

    def go_up(self):
        if self.path and not self.editing:
            self.navigate(self.path.rsplit("/", 1)[0] if "/" in self.path else "")

    def selected(self):
        return [i.data(0, UR) for i in self.files.selectedItems()]

    def open_item(self, it, _col=0):
        i = it.data(0, UR)
        if i["type"] == "dir":
            self.navigate(i["path"])
        elif not self.a_preview.isChecked():
            self.a_preview.setChecked(True)
            self.toggle_preview()

    def file_menu(self, pos):
        m = QMenu(self)
        sel = self.selected()
        if sel:
            m.addAction("Open / Preview", lambda: self.open_item(self.files.selectedItems()[0]))
            m.addAction("Download...", self.download_selected)
            if len(sel) == 1:
                m.addAction("Rename...  (F2)", self.rename_item)
            m.addAction("Move / Copy to...", self.move_copy)
            m.addAction("Copy link", self.copy_link)
            m.addAction("Open on GitHub", self.open_browser)
            m.addAction("History", self.show_history)
            m.addAction("Delete  (Del)", self.delete_selected)
            m.addSeparator()
        m.addAction("Upload files...", self.upload_dialog)
        m.addAction("Upload folder...", self.upload_folder_dialog)
        m.addAction("New folder", self.new_folder)
        m.addAction("New text file", self.new_file)
        m.addAction("Refresh", self.refresh_all)
        m.exec(self.files.viewport().mapToGlobal(pos))

    # ============================================================= preview
    def toggle_preview(self):
        on = self.a_preview.isChecked()
        self.pv_panel.setVisible(on)
        if on:
            self.schedule_preview()

    def schedule_preview(self):
        if self.a_preview.isChecked() and not self.editing:
            self.pv_timer.start()

    def pv_show(self, title, meta, text=None):
        self.pv_title.setText(title)
        self.pv_meta.setText(meta)
        if text is not None:
            self.pv_msg.setText(text)
            self.pv_stack.setCurrentIndex(0)

    def do_preview(self):
        if not self.a_preview.isChecked() or self.editing:
            return
        self.pv_tok += 1
        tok = self.pv_tok
        self.cur_file = None
        self.pv_edit.hide()
        if not self.repo:
            self.pv_show("Preview", "", "Select a repository on the left.")
            return
        sel = self.selected()
        self.pv_dl.setEnabled(bool(sel))
        if not sel:
            r = self.repo
            meta = (f"{'Private' if r['private'] else 'Public'}  |  branch: {self.branch}\n"
                    f"Language: {r.get('language') or '-'}\n"
                    f"Stars: {r.get('stargazers_count', 0)}   Forks: {r.get('forks_count', 0)}   "
                    f"Open issues: {r.get('open_issues_count', 0)}\n"
                    f"Size: {human((r.get('size') or 0) * 1024)}   Last push: {(r.get('pushed_at') or '')[:10]}\n"
                    f"{r['html_url']}")
            self.pv_show(r["full_name"], meta, r.get("description") or "No description.")
            return
        if len(sel) > 1:
            nd = sum(1 for i in sel if i["type"] == "dir")
            nf = len(sel) - nd
            tot = sum(i.get("size", 0) for i in sel if i["type"] == "file")
            self.pv_show(f"{len(sel)} items selected",
                         f"{nd} folder(s), {nf} file(s)\nTotal file size: {human(tot)}", "")
            return
        it = sel[0]
        full, br = self.repo["full_name"], self.branch
        size = it.get("size", 0)
        meta = (f"Path: {it['path']}\nType: {'Folder' if it['type'] == 'dir' else 'File'}"
                + ("" if it["type"] == "dir" else f"\nSize: {human(size)}")
                + f"\nSHA: {(it.get('sha') or '')[:10]}")
        title = it["name"]
        self.pv_show(title, meta, "Loading preview...")

        def fail(msg):
            if tok == self.pv_tok:
                self.pv_show(title, meta, "Could not load preview:\n" + msg)

        if it["type"] == "dir":
            self.fetch_cached(("dir", full, br, it["sha"]),
                              lambda: self.api.list_dir(full, it["path"], br),
                              lambda items: self.pv_fill_dir(tok, title, meta, items), fail)
            return
        ext = os.path.splitext(it["name"])[1].lower()
        key = ("file", full, br, it["sha"])
        getter = lambda: self.api.file_bytes(full, it["path"], br)  # noqa
        if ext in IMG_EXT and size <= MAX_IMG_PREVIEW:
            self.fetch_cached(key, getter, lambda d: self.pv_fill_image(tok, title, meta, d), fail)
        elif size <= MAX_TEXT_PREVIEW:
            self.fetch_cached(key, getter, lambda d: self.pv_fill_text(tok, title, meta, d, it), fail)
        else:
            self.pv_show(title, meta, f"File is too large to preview ({human(size)}).\nUse Download.")

    def fetch_cached(self, key, fn, on_done, on_fail):
        if key in self.cache:
            on_done(self.cache[key])
            return

        def done(res):
            self.cache[key] = res
            while len(self.cache) > 40:
                self.cache.pop(next(iter(self.cache)))
            on_done(res)
        run_bg(lambda log: fn(), done, on_fail)

    def pv_fill_dir(self, tok, title, meta, items):
        if tok != self.pv_tok:
            return
        self.pv_dir.clear()
        items = sorted(items, key=lambda i: (i["type"] != "dir", i["name"].lower()))
        for i in items[:500]:
            d = i["type"] == "dir"
            it = QTreeWidgetItem([i["name"], "" if d else human(i.get("size", 0))])
            it.setIcon(0, self.ic_dir if d else self.ic_file)
            it.setData(0, UR, i)
            self.pv_dir.addTopLevelItem(it)
        self.pv_dir.setColumnWidth(0, 240)
        nd = sum(1 for i in items if i["type"] == "dir")
        self.pv_show(title, meta + f"\nContains: {nd} folder(s), {len(items) - nd} file(s)")
        self.pv_stack.setCurrentIndex(3)

    def pv_dir_open(self, it, _c=0):
        i = it.data(0, UR)
        if i and i["type"] == "dir":
            self.navigate(i["path"])

    def pv_fill_image(self, tok, title, meta, data):
        if tok != self.pv_tok:
            return
        pix = QPixmap()
        if not pix.loadFromData(data):
            self.pv_show(title, meta, "Cannot display this image. Use Download.")
            return
        self.pv_pix = pix
        self.pv_show(title, meta + f"\nImage: {pix.width()} x {pix.height()} px")
        self.pv_stack.setCurrentIndex(2)
        self.rescale_image()

    def rescale_image(self):
        if self.pv_pix is None or self.pv_stack.currentIndex() != 2:
            return
        vp = self.pv_img_scroll.viewport().size()
        pix = self.pv_pix
        if pix.width() > vp.width() - 8 or pix.height() > vp.height() - 8:
            pix = pix.scaled(max(50, vp.width() - 8), max(50, vp.height() - 8),
                             Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.pv_img.setPixmap(pix)

    def pv_fill_text(self, tok, title, meta, data, item):
        if tok != self.pv_tok:
            return
        if b"\0" in data[:8000]:
            self.pv_show(title, meta, "Binary file - cannot preview.\nUse Download to open it.")
            return
        try:
            text, editable = data.decode("utf-8"), True
        except UnicodeDecodeError:
            text, editable = data.decode("utf-8", "replace"), False
        self.pv_crlf = "\r\n" in text
        self.pv_text.setPlainText(text)
        self.pv_show(title, meta)
        self.pv_stack.setCurrentIndex(1)
        if editable:
            self.cur_file = (self.repo["full_name"], item["path"], self.branch)
            self.pv_edit.setText("Edit")
            self.pv_edit.show()

    # ---- edit text file in the panel
    def edit_clicked(self):
        if not self.cur_file:
            return
        if not self.editing:
            self.editing = True
            self.pv_text.setReadOnly(False)
            self.pv_text.setFocus()
            self.pv_edit.setText("Save changes")
            self.pv_discard.show()
            self.files.setEnabled(False)
            self.tree.setEnabled(False)
            self.statusBar().showMessage("Editing - click 'Save changes' to commit, or Discard.")
            return
        msg, ok = QInputDialog.getText(self, "Commit message", "Describe your change:", text="Edit via GitHub Explorer")
        if not ok:
            return
        full, path, br = self.cur_file
        text = self.pv_text.toPlainText()
        if self.pv_crlf:
            text = text.replace("\n", "\r\n")
        data = text.encode("utf-8")

        def done(_):
            self.cache.clear()
            self.end_edit()
            self.list_dir()
        self.run(lambda log: self.api.put_file(full, path, data, msg or "Edit via GitHub Explorer", br),
                 done, "Saving...")

    def discard_edit(self):
        self.end_edit()
        self.cache_pop_current()
        self.do_preview()

    def cache_pop_current(self):
        pass   # cached bytes are still the original, so nothing to drop

    def end_edit(self):
        self.editing = False
        self.pv_text.setReadOnly(True)
        self.pv_edit.setText("Edit")
        self.pv_discard.hide()
        self.files.setEnabled(True)
        self.tree.setEnabled(True)

    # ============================================================== upload
    def upload_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Choose files to upload")
        if paths:
            self.upload_paths(paths)

    def upload_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "Choose folder to upload")
        if d:
            self.upload_paths([d])

    @staticmethod
    def collect_upload(paths):
        jobs = []   # (local_path, relative_path, size)
        for p in paths:
            if os.path.isdir(p):
                root = os.path.dirname(p.rstrip("/\\"))
                for dp, dn, fn in os.walk(p):
                    dn[:] = [d for d in dn if d != ".git"]
                    for f in fn:
                        lp = os.path.join(dp, f)
                        try:
                            jobs.append((lp, os.path.relpath(lp, root).replace("\\", "/"), os.path.getsize(lp)))
                        except OSError:
                            pass
            elif os.path.isfile(p):
                jobs.append((p, os.path.basename(p), os.path.getsize(p)))
        return jobs

    def upload_paths(self, paths, dest=None):
        if self.editing:
            return
        if not self.repos:
            QMessageBox.information(self, APP, "No repositories loaded yet. Wait for the list to load, "
                                               "or create one with 'New Repo'.")
            return
        jobs = self.collect_upload(paths)
        if not jobs:
            QMessageBox.information(self, APP, "No files found to upload.")
            return
        names = [os.path.basename(p.rstrip("/\\")) or p for p in paths]
        d = DestinationDialog(self, self.api, self.repos, self.repo["full_name"] if self.repo else "",
                              self.branch, dest if dest is not None else self.path,
                              f"Upload  -  {len(jobs)} file(s)", names, "upload")
        if not d.exec():
            return
        full, br, base, msg = d.repo, d.branch, d.path, d.message

        def job(log):
            errors, okcount, retry, done_bytes, netfail = [], 0, {}, 0, 0
            total = max(1, sum(s for _, _, s in jobs))
            for n, (lp, rel, size) in enumerate(jobs, 1):
                log(f"Uploading {n}/{len(jobs)}: {rel}", done_bytes * 100 // total)
                rpath = f"{base}/{rel}".lstrip("/")
                last = [0.0]

                def cb(sent, tot, n=n, rel=rel, size=size, base_bytes=done_bytes, last=last):
                    now = time.monotonic()
                    if sent < tot and now - last[0] < 0.12:
                        return
                    last[0] = now
                    frac = sent / tot if tot else 1.0
                    log(f"Uploading {n}/{len(jobs)}: {rel}  ({human(size * frac)} of {human(size)})",
                        int((base_bytes + size * frac) * 100 // total))

                def note(m, base_bytes=done_bytes):
                    log(m, base_bytes * 100 // total)
                try:
                    if size > MAX_UPLOAD:
                        raise GitHubError("file is larger than 50 MB (use 'git' for big files)")
                    with open(lp, "rb") as f:
                        data = f.read()
                    try:
                        self.api.put_file(full, rpath, data, msg, br, progress=cb, notify=note)
                        okcount += 1
                        netfail = 0
                    except GitHubError as e:
                        if str(e).startswith("400"):
                            retry[rpath] = (data, str(e).splitlines()[0])
                        else:
                            raise
                except Cancelled:
                    raise
                except Exception as e:  # noqa
                    errors.append(f"- {rel}: {str(e).splitlines()[0] if str(e).startswith('Network') else e}")
                    netfail = netfail + 1 if str(e).startswith("Network problem") else 0
                    if netfail >= 2 and n < len(jobs):
                        errors.append(f"- stopped: {len(jobs) - n} more file(s) skipped because the "
                                      f"network keeps failing (try More > Test connection)")
                        break
                done_bytes += size
            if retry:
                log(f"Retrying {len(retry)} file(s) with the alternative upload method...", 95)
                try:
                    self.api.commit_files(full, {p: dd for p, (dd, _) in retry.items()}, msg, br)
                    okcount += len(retry)
                except Exception as e:  # noqa
                    for p, (_, first) in retry.items():
                        errors.append(f"- {p}: {first} / fallback: {e}")
            log("Finished", 100)
            if errors:
                raise GitHubError(f"Uploaded {okcount}, failed {len(errors)}:\n" + "\n".join(errors[:10]))
            return okcount

        def done(n):
            self.after_write(full, br, f"Uploaded {n} file(s) to {full}/{base}")
        self.run(job, done, "Uploading...")

    def after_write(self, full, br, message):
        self.cache.clear()
        self.statusBar().showMessage(message, 8000)
        if self.repo and self.repo["full_name"] == full and self.branch == br:
            self.list_dir()

    def new_folder(self):
        if not self.need_repo():
            return
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        if not ok or not name.strip():
            return
        full, br = self.repo["full_name"], self.branch
        p = f"{self.path}/{name.strip()}/.gitkeep".lstrip("/")
        self.run(lambda log: self.api.put_file(full, p, b"", f"Create folder {name}", br),
                 lambda _: self.after_write(full, br, "Folder created."), "Creating folder...")

    def new_file(self):
        if not self.need_repo():
            return
        name, ok = QInputDialog.getText(self, "New file", "File name (e.g. notes.txt):")
        if not ok or not name.strip():
            return
        full, br = self.repo["full_name"], self.branch
        p = f"{self.path}/{name.strip()}".lstrip("/")
        self.run(lambda log: self.api.put_file(full, p, b"", f"Create {name}", br),
                 lambda _: self.after_write(full, br, "File created."), "Creating file...")

    # ===================================================== download / delete
    def download_selected(self):
        if not self.need_repo():
            return
        sel = self.selected()
        if not sel:
            QMessageBox.information(self, APP, "Select files or folders first.")
            return
        dest = QFileDialog.getExistingDirectory(self, "Save to folder")
        if not dest:
            return
        full, br = self.repo["full_name"], self.branch

        def job(log):
            flat = []
            for it in sel:
                self.api.flatten(full, it, br, None, flat)
            if not flat:
                raise GitHubError("Nothing to download.")
            for n, (f, rel) in enumerate(flat, 1):
                log(f"Downloading {rel}", (n - 1) * 100 // len(flat))
                parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
                target = os.path.join(dest, *parts)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as fh:
                    fh.write(self.api.file_bytes(full, f["path"], br))
            log("Finished", 100)
            return len(flat)
        self.run(job, lambda n: self.statusBar().showMessage(f"Saved {n} file(s) to {dest}", 8000),
                 "Downloading...")

    def delete_selected(self):
        if not self.repo or self.editing:
            return
        sel = self.selected()
        if not sel:
            return
        names = ", ".join(i["name"] for i in sel[:8]) + (" ..." if len(sel) > 8 else "")
        if QMessageBox.question(self, "Delete", f"Delete from GitHub?\n\n{names}") != QMessageBox.StandardButton.Yes:
            return
        full, br = self.repo["full_name"], self.branch
        self.run(lambda log: self.api.delete_items(full, sel, br, f"Delete {sel[0]['name']}", log),
                 lambda n: self.after_write(full, br, f"Deleted {n} file(s)."), "Deleting...")

    # =========================================== rename / move / copy items
    def transfer(self, items, dfull, dbr, dpath, move, msg, rename_to=None):
        sfull, sbr = self.repo["full_name"], self.branch
        same = (sfull == dfull and sbr == dbr)
        if same:
            for it in items:
                if it["type"] == "dir" and (dpath == it["path"] or dpath.startswith(it["path"] + "/")):
                    QMessageBox.warning(self, APP, f"Cannot move/copy '{it['name']}' into itself.")
                    return
        first = items[0]["name"]

        def job(log):
            flat = []
            for it in items:
                self.api.flatten(sfull, it, sbr, None, flat)
            if not flat:
                raise GitHubError("Nothing to transfer (folder is empty).")
            done = 0
            for n, (f, rel) in enumerate(flat, 1):
                log(f"{'Moving' if move else 'Copying'} {rel}", (n - 1) * 100 // len(flat))
                if rename_to:
                    rel = rename_to + rel[len(first):]
                dst = f"{dpath}/{rel}".lstrip("/")
                if same and dst == f["path"]:
                    continue
                data = self.api.file_bytes(sfull, f["path"], sbr)
                self.api.put_file(dfull, dst, data, msg, dbr)
                if move:
                    self.api.delete_file(sfull, f, sbr, msg)
                done += 1
            log("Finished", 100)
            return done

        def finished(n):
            self.cache.clear()
            self.statusBar().showMessage(f"{'Moved' if move else 'Copied'} {n} file(s).", 8000)
            self.list_dir()
        self.run(job, finished, "Working...")

    def move_copy(self):
        if not self.need_repo() or self.editing:
            return
        sel = self.selected()
        if not sel:
            QMessageBox.information(self, APP, "Select files or folders first.")
            return
        d = DestinationDialog(self, self.api, self.repos, self.repo["full_name"], self.branch, self.path,
                              "Move / Copy to...", [i["name"] for i in sel], "move")
        if d.exec():
            self.transfer(sel, d.repo, d.branch, d.path, d.move,
                          f"{'Move' if d.move else 'Copy'} {sel[0]['name']} via GitHub Explorer")

    def rename_item(self):
        if not self.repo or self.editing:
            return
        sel = self.selected()
        if len(sel) != 1:
            return
        i = sel[0]
        new, ok = QInputDialog.getText(self, "Rename", "New name:", text=i["name"])
        new = new.strip()
        if not ok or not new or new == i["name"]:
            return
        if "/" in new or "\\" in new:
            QMessageBox.warning(self, APP, "Name cannot contain / or \\")
            return
        parent = i["path"].rsplit("/", 1)[0] if "/" in i["path"] else ""
        self.transfer([i], self.repo["full_name"], self.branch, parent, True,
                      f"Rename {i['name']} to {new}", rename_to=new)

    # ============================================================== history
    def show_history(self):
        if not self.need_repo():
            return
        sel = self.selected()
        path = sel[0]["path"] if len(sel) == 1 else (self.path or None)
        HistoryDialog(self, self.api, self.repo["full_name"], self.branch, path).exec()

    # ======================================================== repo actions
    def new_repo(self):
        d = NewRepoDialog(self)
        if d.exec() and d.name.text().strip():
            self.run(lambda log: self.api.create_repo(d.name.text().strip(), d.desc.text(),
                                                      d.private.isChecked(), d.readme.isChecked()),
                     lambda _: self.load_repos(), "Creating repository...")

    def set_visibility(self, private):
        if not self.need_repo():
            return
        r = self.repo
        word = "PRIVATE (hidden)" if private else "PUBLIC (visible to everyone)"
        if QMessageBox.question(self, "Visibility", f"Make {r['full_name']} {word}?") != QMessageBox.StandardButton.Yes:
            return

        def done(new):
            self.repo = new
            self.load_repos()
        self.run(lambda log: self.api.update_repo(r["full_name"], private=private), done, "Updating visibility...")

    def fork_repo(self):
        if self.need_repo():
            self.run(lambda log: self.api.fork(self.repo["full_name"]),
                     lambda _: (self.load_repos(), QMessageBox.information(
                         self, APP, "Fork requested. It may take a few seconds to appear.")), "Forking...")

    def toggle_star(self):
        if not self.need_repo():
            return
        full = self.repo["full_name"]
        r = QMessageBox.question(self, "Star", f"Star {full}?\n(Yes = star, No = unstar)",
                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No |
                                 QMessageBox.StandardButton.Cancel)
        if r == QMessageBox.StandardButton.Cancel:
            return
        on = r == QMessageBox.StandardButton.Yes
        self.run(lambda log: self.api.star(full, on), lambda _: self.load_repos(), "Updating star...")

    def rename_repo(self):
        if not self.need_repo():
            return
        r = self.repo
        new, ok = QInputDialog.getText(self, "Rename repository", "New name:", text=r["name"])
        if ok and new.strip() and new != r["name"]:
            def done(x):
                self.repo = x
                self.load_repos()
            self.run(lambda log: self.api.update_repo(r["full_name"], name=new.strip()), done, "Renaming...")

    def new_branch(self):
        if not self.need_repo():
            return
        name, ok = QInputDialog.getText(self, "New branch", f"New branch name (copy of '{self.branch}'):")
        name = name.strip()
        if not ok or not name:
            return
        full, src = self.repo["full_name"], self.branch

        def done(_):
            self.branch = name
            self.path = ""
            self.history.clear()
            run_bg(lambda log: self.api.branches(full), lambda names: self.fill_branches(full, names))
            self.list_dir()
        self.run(lambda log: self.api.create_branch(full, name, src), done, "Creating branch...")

    def delete_repo(self):
        if not self.need_repo():
            return
        r = self.repo
        txt, ok = QInputDialog.getText(
            self, "Delete repository",
            f"This is PERMANENT.\nType the repo name ({r['name']}) to confirm:")
        if ok and txt == r["name"]:
            def done(_):
                self.repo = None
                self.files.clear()
                self.addr.clear()
                self.load_repos()
                self.schedule_preview()
            self.run(lambda log: self.api.delete_repo(r["full_name"]), done, "Deleting repository...")

    def download_zip(self):
        if not self.need_repo():
            return
        r = self.repo
        dest, _ = QFileDialog.getSaveFileName(self, "Save ZIP", f"{r['name']}-{self.branch}.zip", "ZIP (*.zip)")
        if not dest:
            return
        br = self.branch
        self.run(lambda log: self.api.download_zip(r["full_name"], br, dest, log),
                 lambda _: self.statusBar().showMessage(f"Saved {dest}", 8000), "Downloading ZIP...")

    def clone_repo(self):
        if not self.need_repo():
            return
        dest = QFileDialog.getExistingDirectory(self, "Clone into folder")
        if not dest:
            return
        r, token, br = self.repo, self.api.token, self.branch
        target = os.path.join(dest, r["name"])

        def job(log):
            if shutil.which("git"):
                log("Cloning with git...")
                url = f"https://x-access-token:{token}@github.com/{r['full_name']}.git"
                p = subprocess.run(["git", "clone", url, target], capture_output=True, text=True)
                if p.returncode:
                    raise GitHubError(p.stderr.replace(token, "***"))
                subprocess.run(["git", "-C", target, "remote", "set-url", "origin", r["clone_url"]])
                return "git clone"
            log("git not found - downloading ZIP instead...")
            os.makedirs(target, exist_ok=True)
            zp = target + ".zip"
            self.api.download_zip(r["full_name"], br, zp, log)
            shutil.unpack_archive(zp, target)
            os.remove(zp)
            return "zip"
        self.run(job, lambda how: QMessageBox.information(self, APP, f"Copied to:\n{target}\n(method: {how})"),
                 "Copying repository...")

    # ================================================================ misc
    def test_connection(self):
        self.run(lambda log: self.api.speed_test(log),
                 lambda txt: QMessageBox.information(self, "Connection test", txt), "Testing connection...")

    def change_token(self):
        QSettings("GitHubExplorer", "GitHubExplorer").remove("token")
        QMessageBox.information(self, APP, "Saved token removed. The app will close - "
                                           "start it again and paste the new token.")
        QApplication.quit()

    def show_shortcuts(self):
        QMessageBox.information(self, "Keyboard shortcuts",
                                "F5  Refresh\nF2  Rename\nDel  Delete\nBackspace  Up one folder\n"
                                "Alt+Left  Back\nCtrl+U  Upload files\nAlt+P  Preview panel\n\n"
                                "Drag files from Windows Explorer into the list.\n"
                                "Drop ON a folder row to upload into that folder.")

    def current_url(self):
        if not self.repo:
            return None
        sel = self.selected()
        base = self.repo["html_url"]
        if sel:
            kind = "tree" if sel[0]["type"] == "dir" else "blob"
            return f"{base}/{kind}/{self.branch}/{sel[0]['path']}"
        return base

    def copy_link(self):
        if self.need_repo():
            QGuiApplication.clipboard().setText(self.current_url())
            self.statusBar().showMessage("Link copied: " + self.current_url(), 6000)

    def copy_clone_url(self):
        if self.need_repo():
            QGuiApplication.clipboard().setText(self.repo["clone_url"])
            self.statusBar().showMessage("Clone URL copied.", 6000)

    def open_browser(self):
        if self.need_repo():
            webbrowser.open(self.current_url())

    def invite(self):
        if not self.need_repo():
            return
        user, ok = QInputDialog.getText(self, "Invite collaborator", "GitHub username:")
        if not ok or not user.strip():
            return
        perm, ok = QInputDialog.getItem(self, "Permission", "Access level:",
                                        ["pull (read only)", "push (read & write)", "admin"], 0, False)
        if ok:
            full = self.repo["full_name"]
            self.run(lambda log: self.api.invite(full, user.strip(), perm.split()[0]),
                     lambda _: QMessageBox.information(self, APP, f"Invitation sent to {user}."),
                     "Sending invitation...")


# ---------------------------------------------------------------------- main
def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    settings = QSettings("GitHubExplorer", "GitHubExplorer")
    token = (settings.value("token", "") or "").strip()
    if not token and shutil.which("gh"):
        # Browser sign-in via GitHub CLI ("gh auth login") - no manual token needed
        try:
            flags = 0x08000000 if os.name == "nt" else 0   # no console flash
            p = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True,
                               timeout=5, creationflags=flags)
            if p.returncode == 0:
                token = p.stdout.strip()
        except Exception:
            pass
    if not token:
        token, ok = QInputDialog.getText(
            None, APP,
            "Paste your GitHub CLASSIC Personal Access Token.\n"
            "Create: github.com/settings/tokens > Generate new token (classic)\n"
            "Tick scopes: repo, delete_repo",
            QLineEdit.EchoMode.Password)
        token = token.strip()
        if not ok or not token:
            return
    w = MainWindow(API(token))   # window opens instantly; login is checked in background
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
