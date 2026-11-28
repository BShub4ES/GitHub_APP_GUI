#!/usr/bin/env python3
"""
GitHub Explorer - manage GitHub like Windows Explorer.

Install:   pip install PyQt6 requests
Run:       python github_explorer.py
Token:     GitHub > Settings > Developer settings > Personal access tokens (classic)
           Tick scopes: repo, delete_repo  (delete_repo only if you want to delete repos)

Features
  * Repo tree (My repos / Starred), public/private icons
  * Browse folders, back/up, address bar, branch selector
  * Upload files/folders (button or drag & drop from Windows Explorer)
  * Download files/folders, view text files, rename, delete, new folder, new file
  * Create / rename / delete repos, make Public <-> Private, Fork, Star
  * Share: copy link, copy clone URL, invite collaborator, open in browser
  * Clone to your PC (uses git if installed, otherwise downloads a ZIP)
"""
import base64
import os
import shutil
import subprocess
import sys
import webbrowser
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from PyQt6.QtCore import Qt, QSettings, QThread, pyqtSignal
from PyQt6.QtGui import QAction, QGuiApplication
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QStyle,
    QToolBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

APP = "GitHub Explorer"


# ----------------------------------------------------------------- API layer
class GitHubError(Exception):
    pass


class API:
    BASE = "https://api.github.com"

    def __init__(self, token):
        self.token = token
        self.s = requests.Session()
        retry = Retry(total=3, backoff_factor=0.6, status_forcelist=(502, 503, 504),
                      allowed_methods=frozenset(["GET", "PUT", "DELETE", "PATCH", "HEAD"]))
        self.s.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8))
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def req(self, method, path, ok=(200, 201, 204), **kw):
        url = path if path.startswith("http") else self.BASE + path
        r = self.s.request(method, url, timeout=(10, 120), **kw)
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
                        "then click 'Change Token' in the toolbar.")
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

    # user / repos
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

    def invite(self, full, user, perm):
        self.req("PUT", f"/repos/{full}/collaborators/{user}", json={"permission": perm},
                 ok=(200, 201, 204))

    # contents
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

    def put_file(self, full, path, data, msg, branch):
        body = {"message": msg, "content": base64.b64encode(data).decode(), "branch": branch}
        sha = self.sha_of(full, path, branch)
        if sha:
            body["sha"] = sha
        self.req("PUT", self.cpath(full, path), json=body)

    def commit_files(self, full, files, msg, branch):
        """Fallback uploader (Git Data API): all files in ONE commit.
        files = {repo_path: bytes}. Repo must already have at least one commit."""
        ref = self.req("GET", f"/repos/{full}/git/ref/heads/{quote(branch, safe='/')}").json()
        parent = ref["object"]["sha"]
        base_tree = self.req("GET", f"/repos/{full}/git/commits/{parent}").json()["tree"]["sha"]
        entries = []
        for path, data in files.items():
            blob = self.req("POST", f"/repos/{full}/git/blobs", json={
                "content": base64.b64encode(data).decode(), "encoding": "base64"}).json()
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = self.req("POST", f"/repos/{full}/git/trees",
                        json={"base_tree": base_tree, "tree": entries}).json()
        commit = self.req("POST", f"/repos/{full}/git/commits", json={
            "message": msg, "tree": tree["sha"], "parents": [parent]}).json()
        self.req("PATCH", f"/repos/{full}/git/refs/heads/{quote(branch, safe='/')}",
                 json={"sha": commit["sha"]})

    def delete_item(self, full, item, branch, msg, log):
        if item["type"] == "dir":
            for sub in self.list_dir(full, item["path"], branch):
                self.delete_item(full, sub, branch, msg, log)
        else:
            log(f"Deleting {item['path']}")
            self.req("DELETE", self.cpath(full, item["path"]),
                     json={"message": msg, "sha": item["sha"], "branch": branch})

    def download_item(self, full, item, dest_dir, ref, log):
        target = os.path.join(dest_dir, item["name"])
        if item["type"] == "dir":
            os.makedirs(target, exist_ok=True)
            for sub in self.list_dir(full, item["path"], ref):
                self.download_item(full, sub, target, ref, log)
        else:
            log(f"Downloading {item['path']}")
            with open(target, "wb") as f:
                f.write(self.file_bytes(full, item["path"], ref))


# ------------------------------------------------------------------- worker
class Worker(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    progress = pyqtSignal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(self.progress.emit))
        except Exception as e:  # noqa
            self.failed.emit(str(e))


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


# ------------------------------------------------------------------ widgets
class DropTree(QTreeWidget):
    filesDropped = pyqtSignal(list)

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
        if paths:
            self.filesDropped.emit(paths)
            e.acceptProposedAction()


class NewRepoDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("New repository")
        self.name = QLineEdit()
        self.desc = QLineEdit()
        self.private = QCheckBox("Private (only you and people you invite can see it)")
        self.private.setChecked(True)
        self.readme = QCheckBox("Add a README file")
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


class ViewDialog(QDialog):
    def __init__(self, parent, title, text):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(800, 600)
        box = QPlainTextEdit(text)
        box.setReadOnly(True)
        box.setStyleSheet("font-family: Consolas, monospace; font-size: 10pt;")
        lay = QVBoxLayout(self)
        lay.addWidget(box)


# -------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self, api, user=None):
        super().__init__()
        self.api, self.user = api, user
        self.repo = None          # dict of the selected repo
        self.branch = None
        self.path = ""
        self.history = []         # back stack of (full, branch, path)
        self.workers = []
        self.items = []
        self.setWindowTitle(APP)
        self.resize(1200, 700)
        st = self.style()
        self.ic_dir = st.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.ic_file = st.standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        self.ic_pub = st.standardIcon(QStyle.StandardPixmap.SP_DriveNetIcon)
        self.ic_priv = st.standardIcon(QStyle.StandardPixmap.SP_DialogCancelButton)
        self.build_ui()
        self.load_repos()

    # ---- UI
    def act(self, text, fn, icon=None, tip=None):
        a = QAction(text, self)
        if icon is not None:
            a.setIcon(self.style().standardIcon(icon))
        a.setToolTip(tip or text)
        a.triggered.connect(lambda _=False: fn())
        return a

    def build_ui(self):
        SP = QStyle.StandardPixmap
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.addToolBar(tb)
        self.a_back = self.act("Back", self.go_back, SP.SP_ArrowBack)
        self.a_up = self.act("Up", self.go_up, SP.SP_ArrowUp)
        self.a_refresh = self.act("Refresh", self.refresh_all, SP.SP_BrowserReload)
        self.a_newrepo = self.act("New Repo", self.new_repo, SP.SP_FileDialogNewFolder)
        self.a_upload = self.act("Upload", self.upload_dialog, SP.SP_ArrowUp, "Upload files")
        self.a_upload_dir = self.act("Upload Folder", self.upload_folder_dialog, SP.SP_DirOpenIcon)
        self.a_download = self.act("Download", self.download_selected, SP.SP_ArrowDown)
        self.a_newfolder = self.act("New Folder", self.new_folder, SP.SP_FileDialogNewFolder)
        self.a_delete = self.act("Delete", self.delete_selected, SP.SP_TrashIcon)
        self.a_clone = self.act("Clone to PC", self.clone_repo, SP.SP_DriveHDIcon)
        self.a_token = self.act("Change Token", self.change_token, SP.SP_BrowserStop,
                                "Sign in with a different token")
        for a in (self.a_back, self.a_up, self.a_refresh):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.a_newrepo, self.a_upload, self.a_upload_dir, self.a_download,
                  self.a_newfolder, self.a_delete, self.a_clone, self.a_token):
            tb.addAction(a)
        tb.addSeparator()
        # Share menu button
        share_btn = QPushButton(" Share ")
        share_btn.setIcon(self.style().standardIcon(SP.SP_MessageBoxInformation))
        m = QMenu(share_btn)
        m.addAction("Copy link", self.copy_link)
        m.addAction("Copy clone URL", self.copy_clone_url)
        m.addAction("Invite collaborator...", self.invite)
        m.addAction("Open in browser", self.open_browser)
        share_btn.setMenu(m)
        tb.addWidget(share_btn)
        # Repo menu button
        repo_btn = QPushButton(" Repository ")
        repo_btn.setIcon(self.style().standardIcon(SP.SP_ComputerIcon))
        self.repo_menu = QMenu(repo_btn)
        self.repo_menu.addAction("Make Public", lambda: self.set_visibility(False))
        self.repo_menu.addAction("Make Private (hide)", lambda: self.set_visibility(True))
        self.repo_menu.addSeparator()
        self.repo_menu.addAction("Fork (copy to my account)", self.fork_repo)
        self.repo_menu.addAction("Star / Unstar", self.toggle_star)
        self.repo_menu.addAction("Rename repository...", self.rename_repo)
        self.repo_menu.addSeparator()
        self.repo_menu.addAction("Delete repository...", self.delete_repo)
        repo_btn.setMenu(self.repo_menu)
        tb.addWidget(repo_btn)

        # address bar
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(6, 4, 6, 4)
        self.addr = QLineEdit()
        self.addr.setReadOnly(True)
        self.branch_box = QComboBox()
        self.branch_box.setMinimumWidth(140)
        self.branch_box.activated.connect(self.branch_changed)
        h.addWidget(QLabel("Location:"))
        h.addWidget(self.addr, 1)
        h.addWidget(QLabel("Branch:"))
        h.addWidget(self.branch_box)

        # left repo tree
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Repositories")
        self.tree.itemClicked.connect(self.repo_clicked)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(
            lambda pos: self.repo_menu.exec(self.tree.viewport().mapToGlobal(pos)))

        # right file list
        self.files = DropTree()
        self.files.setHeaderLabels(["Name", "Size", "Type"])
        self.files.setRootIsDecorated(False)
        self.files.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.files.setColumnWidth(0, 420)
        self.files.itemDoubleClicked.connect(self.open_item)
        self.files.filesDropped.connect(self.upload_paths)
        self.files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.files.customContextMenuRequested.connect(self.file_menu)

        split = QSplitter()
        split.addWidget(self.tree)
        split.addWidget(self.files)
        split.setSizes([300, 900])
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(bar)
        v.addWidget(split, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready. Tip: drag files from Windows Explorer into the right panel to upload.")

    # ---- background tasks
    def run(self, fn, on_done=None, busy="Working..."):
        w = Worker(fn)
        self.workers.append(w)
        self.statusBar().showMessage(busy)
        w.progress.connect(self.statusBar().showMessage)

        def finished(res):
            self.statusBar().showMessage("Done.", 4000)
            if on_done:
                on_done(res)

        def failed(msg):
            self.statusBar().showMessage("Error.", 4000)
            QMessageBox.warning(self, APP, msg)

        def cleanup():  # only after the thread has fully stopped
            if w in self.workers:
                self.workers.remove(w)
            w.deleteLater()

        w.done.connect(finished)
        w.failed.connect(failed)
        w.finished.connect(cleanup)
        w.start()

    # ---- repos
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
        if self.user:
            self.setWindowTitle(f"{APP} - {self.user['login']}")
        try:  # token proved good: remember it
            QSettings("GitHubExplorer", "GitHubExplorer").setValue("token", self.api.token)
        except Exception:
            pass
        self.tree.clear()
        for title, repos in (("My Repositories", mine), ("Starred", starred)):
            root = QTreeWidgetItem([f"{title} ({len(repos)})"])
            root.setIcon(0, self.ic_dir)
            self.tree.addTopLevelItem(root)
            for r in repos:
                it = QTreeWidgetItem([r["full_name"]])
                it.setIcon(0, self.ic_priv if r["private"] else self.ic_pub)
                it.setToolTip(0, ("Private" if r["private"] else "Public") + " - " + (r.get("description") or ""))
                it.setData(0, Qt.ItemDataRole.UserRole, r)
                root.addChild(it)
            root.setExpanded(title == "My Repositories")

    def repo_clicked(self, item):
        r = item.data(0, Qt.ItemDataRole.UserRole)
        if not r:
            return
        self.repo = r
        self.branch = r["default_branch"]
        self.path = ""
        self.history.clear()
        self.run(lambda log: self.api.branches(r["full_name"]), self.fill_branches, "Loading branches...")
        self.list_dir()

    def fill_branches(self, names):
        self.branch_box.clear()
        self.branch_box.addItems(names or [self.branch])
        if self.branch in names:
            self.branch_box.setCurrentText(self.branch)

    def branch_changed(self):
        self.branch = self.branch_box.currentText()
        self.path = ""
        self.list_dir()

    def need_repo(self):
        if not self.repo:
            QMessageBox.information(self, APP, "Select a repository on the left first.")
            return False
        return True

    def refresh_all(self):
        self.load_repos()
        if self.repo:
            self.list_dir()

    # ---- browsing
    def list_dir(self, push=False):
        if not self.repo:
            return
        full, br, path = self.repo["full_name"], self.branch, self.path
        self.addr.setText(f"{full} / {br} / {path}" if path else f"{full} / {br}")
        self.run(lambda log: self.api.list_dir(full, path, br), self.fill_files, "Loading...")

    def fill_files(self, items):
        self.items = sorted(items, key=lambda i: (i["type"] != "dir", i["name"].lower()))
        self.files.clear()
        for i in self.items:
            isdir = i["type"] == "dir"
            it = QTreeWidgetItem([i["name"], "" if isdir else human(i.get("size", 0)),
                                  "Folder" if isdir else (os.path.splitext(i["name"])[1][1:].upper() + " File").strip()])
            it.setIcon(0, self.ic_dir if isdir else self.ic_file)
            it.setData(0, Qt.ItemDataRole.UserRole, i)
            self.files.addTopLevelItem(it)
        if not self.items:
            self.statusBar().showMessage("This folder is empty. Drag files here to upload.")

    def navigate(self, path):
        self.history.append(self.path)
        self.path = path
        self.list_dir()

    def go_back(self):
        if self.history:
            self.path = self.history.pop()
            self.list_dir()

    def go_up(self):
        if self.path:
            self.navigate(self.path.rsplit("/", 1)[0] if "/" in self.path else "")

    def selected(self):
        return [i.data(0, Qt.ItemDataRole.UserRole) for i in self.files.selectedItems()]

    def open_item(self, it):
        i = it.data(0, Qt.ItemDataRole.UserRole)
        if i["type"] == "dir":
            self.navigate(i["path"])
        else:
            self.view_file(i)

    def view_file(self, i):
        full, br = self.repo["full_name"], self.branch
        if i.get("size", 0) > 1_000_000:
            QMessageBox.information(self, APP, "File is larger than 1 MB. Use Download instead.")
            return

        def done(data):
            try:
                ViewDialog(self, i["name"], data.decode("utf-8")).exec()
            except UnicodeDecodeError:
                QMessageBox.information(self, APP, "Binary file - use Download to open it.")
        self.run(lambda log: self.api.file_bytes(full, i["path"], br), done, "Opening...")

    def file_menu(self, pos):
        m = QMenu(self)
        sel = self.selected()
        if sel:
            m.addAction("Open", lambda: self.open_item(self.files.selectedItems()[0]))
            m.addAction("Download", self.download_selected)
            if len(sel) == 1 and sel[0]["type"] == "file":
                m.addAction("Rename...", self.rename_file)
            m.addAction("Copy link", self.copy_link)
            m.addAction("Delete", self.delete_selected)
            m.addSeparator()
        m.addAction("Upload files...", self.upload_dialog)
        m.addAction("Upload folder...", self.upload_folder_dialog)
        m.addAction("New folder", self.new_folder)
        m.addAction("New text file", self.new_file)
        m.addAction("Refresh", self.list_dir)
        m.exec(self.files.viewport().mapToGlobal(pos))

    # ---- upload
    def upload_dialog(self):
        if not self.need_repo():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Choose files to upload")
        if paths:
            self.upload_paths(paths)

    def upload_folder_dialog(self):
        if not self.need_repo():
            return
        d = QFileDialog.getExistingDirectory(self, "Choose folder to upload")
        if d:
            self.upload_paths([d])

    def upload_paths(self, paths):
        if not self.need_repo():
            return
        msg, ok = QInputDialog.getText(self, "Commit message", "Describe this upload:",
                                       text="Upload via GitHub Explorer")
        if not ok:
            return
        full, br, base = self.repo["full_name"], self.branch, self.path
        jobs = []
        for p in paths:
            if os.path.isdir(p):
                root = os.path.dirname(p.rstrip("/\\"))
                for dp, dn, fn in os.walk(p):
                    dn[:] = [d for d in dn if d != ".git"]
                    for f in fn:
                        lp = os.path.join(dp, f)
                        jobs.append((lp, os.path.relpath(lp, root).replace("\\", "/")))
            else:
                jobs.append((p, os.path.basename(p)))

        def job(log):
            errors, okcount, retry = [], 0, {}
            for n, (lp, rel) in enumerate(jobs, 1):
                log(f"Uploading {n}/{len(jobs)}: {rel}")
                rpath = f"{base}/{rel}".lstrip("/")
                try:
                    size = os.path.getsize(lp)
                    if size > 50 * 1024 * 1024:
                        raise GitHubError("file is larger than 50 MB (use 'git' for big files)")
                    with open(lp, "rb") as f:
                        data = f.read()
                    try:
                        self.api.put_file(full, rpath, data, msg, br)
                        okcount += 1
                    except GitHubError as e:
                        if str(e).startswith("400"):
                            retry[rpath] = (data, str(e).splitlines()[0])
                        else:
                            raise
                except Exception as e:  # noqa
                    errors.append(f"- {rel}: {e}")
            if retry:
                log(f"Retrying {len(retry)} file(s) with the alternative upload method...")
                try:
                    self.api.commit_files(full, {p: d for p, (d, _) in retry.items()}, msg, br)
                    okcount += len(retry)
                except Exception as e:  # noqa
                    for p, (_, first) in retry.items():
                        errors.append(f"- {p}: {first} / fallback: {e}")
            if errors:
                raise GitHubError(f"Uploaded {okcount}, failed {len(errors)}:\n" + "\n".join(errors[:10]))
            return okcount
        self.run(job, lambda n: (self.list_dir(), self.statusBar().showMessage(f"Uploaded {n} file(s).", 5000)),
                 "Uploading...")

    def new_folder(self):
        if not self.need_repo():
            return
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        if not ok or not name.strip():
            return
        full, br = self.repo["full_name"], self.branch
        p = f"{self.path}/{name.strip()}/.gitkeep".lstrip("/")
        self.run(lambda log: self.api.put_file(full, p, b"", f"Create folder {name}", br),
                 lambda _: self.list_dir(), "Creating folder...")

    def new_file(self):
        if not self.need_repo():
            return
        name, ok = QInputDialog.getText(self, "New file", "File name (e.g. notes.txt):")
        if not ok or not name.strip():
            return
        full, br = self.repo["full_name"], self.branch
        p = f"{self.path}/{name.strip()}".lstrip("/")
        self.run(lambda log: self.api.put_file(full, p, b"", f"Create {name}", br),
                 lambda _: self.list_dir(), "Creating file...")

    # ---- download / delete / rename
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
            for i in sel:
                self.api.download_item(full, i, dest, br, log)
        self.run(job, lambda _: self.statusBar().showMessage(f"Saved to {dest}", 6000), "Downloading...")

    def delete_selected(self):
        if not self.need_repo():
            return
        sel = self.selected()
        if not sel:
            return
        names = ", ".join(i["name"] for i in sel)
        if QMessageBox.question(self, "Delete", f"Delete from GitHub?\n\n{names}") != QMessageBox.StandardButton.Yes:
            return
        full, br = self.repo["full_name"], self.branch

        def job(log):
            for i in sel:
                self.api.delete_item(full, i, br, f"Delete {i['name']}", log)
        self.run(job, lambda _: self.list_dir(), "Deleting...")

    def rename_file(self):
        sel = self.selected()
        if len(sel) != 1 or sel[0]["type"] != "file":
            return
        i = sel[0]
        new, ok = QInputDialog.getText(self, "Rename", "New name:", text=i["name"])
        if not ok or not new.strip() or new == i["name"]:
            return
        full, br = self.repo["full_name"], self.branch
        newpath = (i["path"].rsplit("/", 1)[0] + "/" + new) if "/" in i["path"] else new

        def job(log):
            data = self.api.file_bytes(full, i["path"], br)
            self.api.put_file(full, newpath, data, f"Rename {i['name']} to {new}", br)
            self.api.delete_item(full, i, br, f"Rename {i['name']} to {new}", log)
        self.run(job, lambda _: self.list_dir(), "Renaming...")

    # ---- repo operations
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
            self.run(lambda log: self.api.delete_repo(r["full_name"]), done, "Deleting repository...")

    def clone_repo(self):
        if not self.need_repo():
            return
        dest = QFileDialog.getExistingDirectory(self, "Clone into folder")
        if not dest:
            return
        r, token = self.repo, self.api.s.headers["Authorization"].split()[1]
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
            data = self.api.req("GET", f"/repos/{r['full_name']}/zipball/{self.branch}").content
            zp = target + ".zip"
            with open(zp, "wb") as f:
                f.write(data)
            shutil.unpack_archive(zp, target)
            os.remove(zp)
            return "zip"
        self.run(job, lambda how: QMessageBox.information(self, APP, f"Copied to:\n{target}\n(method: {how})"),
                 "Copying repository...")

    def change_token(self):
        QSettings("GitHubExplorer", "GitHubExplorer").remove("token")
        QMessageBox.information(self, APP, "Saved token removed. The app will close - "
                                           "start it again and paste the new token.")
        QApplication.quit()

    # ---- share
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
