"""Inputs shared by the tasks of a single statistics computation."""
from collections import defaultdict
from pathlib import Path

from . import donelib, gitwork, nowlib, sessions, taskwork
from .csvio import as_int
from .entitylib import project_codes
from .file_entries import project_path


class BoardWork:
    def __init__(self, store, tasks, sessions_by_id, mentions, events, done):
        self.store = store
        self.sessions = sessions_by_id
        self.session_order = {sid: i for i, sid in enumerate(sessions_by_id)}
        self.links = taskwork.commit_links(store)
        self._linked_tasks = {tid for tids in self.links.values() for tid in tids}
        self.tasks = {row["id"]: row for row in tasks}
        self.events = events
        self.bounds = defaultdict(list)
        self.done = defaultdict(list)
        self.named_in = defaultdict(set)
        self.mention_agents = defaultdict(set)
        session_at = {}
        for sid, row in self.sessions.items():
            agent = row["agent_id"]
            numbers = {as_int(t["n"]) for t in row["turns"]}
            if numbers:
                self.bounds[agent].append((sid, min(numbers), max(numbers)))
            for n in numbers:
                session_at.setdefault((agent, n), sid)
        for row in done:
            if row.get("result") in donelib.RESOLVED:
                self.done[row["task_id"]].append((row["agent_id"], as_int(row.get("start_turn"), 1), as_int(row.get("turn"))))
        raw_marks = defaultdict(lambda: defaultdict(set))
        user_marks = defaultdict(lambda: defaultdict(set))
        def mark(sid, agent, n, tid, role):
            row = self.sessions.get(sid)
            if row and n in row["filing"]:
                return
            self.named_in[tid].add(sid)
            if role == "user":
                user_marks[agent][n].add(tid)
        for m in mentions:
            sid, agent, n, tid = m["session_id"], m["agent_id"], as_int(m["turn"]), m["task_id"]
            self.mention_agents[tid].add(agent)
            if sid:
                raw_marks[sid][n].add(tid)
            mark(sid, agent, n, tid, m["role"])
        for m in nowlib.rows(store):
            if m.get("column") == "doing" and m.get("task_id"):
                agent, n = m["agent_id"], as_int(m["turn"])
                mark(m.get("session_id") or session_at.get((agent, n), ""), agent, n, m["task_id"], "user")
        for agent, n, tid in nowlib.card_turns(store, set(self.bounds), ("started",), skip_server=True):
            mark(session_at.get((agent, n), ""), agent, n, tid, "user")
        self.estimated = taskwork._ranges_by_task(raw_marks)
        self.user_ranges = taskwork._ranges_by_task(user_marks)
        self._session_work = {}
        self._project_repos = {}
        self._repo_commits = {}
        self._fallback = {}
        self._logs = {}
        self._signed_tasks = {}
        self._task_keys = {}
        self._claims = {}
        self._competitors = {}
        self._failed_chats = set()
        self._failed_sessions = set()
        self._failed_tasks = set()

    def chat_repo(self, chat: Path) -> Path | None:
        repo, confirmed = gitwork.chat_repository(chat)
        if not confirmed:
            self._failed_chats.add(chat)
        return repo

    def project_repo(self, code: str) -> tuple[Path | None, bool]:
        if code not in self._project_repos:
            self._project_repos[code] = gitwork.dir_repository(project_path(self.store, code))
        return self._project_repos[code]

    def has_repo_commits(self, tid: str) -> bool:
        """Read project/mention repos for ``tid`` and report whether signed or linked commits exist."""
        log = self.repo_log(tid)
        if tid in self._failed_tasks:
            return False
        key = self._task_keys.get(tid)
        if key is not None and tid in self._signed_tasks.get(key, ()):
            return True
        if tid in self._linked_tasks:
            return any(c.sha[:7] in self.links and tid in self.links[c.sha[:7]] for c in log)
        return False

    def mark_incomplete(self, tid: str) -> None:
        self._failed_tasks.add(tid)

    def git_incomplete(self, tid: str) -> bool:
        return tid in self._failed_tasks

    def with_done(self, tid, spans):
        for agent, lo, hi in self.done[tid]:
            taskwork._apply_done(spans, lo, hi, self.bounds[agent])
        return spans

    def work_sessions(self, tid):
        spans = {}
        by_chat = self.user_ranges.get(tid, {})
        for sid in sorted(self.named_in[tid], key=lambda sid: self.session_order.get(sid, -1)):
            row = self.sessions.get(sid)
            if row and (ranges := by_chat.get(row["agent_id"])):
                if any(lo <= as_int(t["n"]) <= hi for t in row["turns"] for lo, hi in ranges):
                    spans[sid] = ranges
        return self.with_done(tid, spans)

    def session_work(self, sid, chat):
        if sid not in self._session_work:
            row = self.sessions[sid]
            repo = self.chat_repo(chat)
            history = self.commits(repo) if repo is not None else []
            if chat in self._failed_chats or (repo is not None and repo not in self._repo_commits):
                self._failed_sessions.add(sid)
            work, _ = gitwork.session_work(chat, row["created_date"] or "", row["end_time"] or "",
                                           row["turns"], history=history)
            self._session_work[sid] = [{"commits": w["commits"]} if w and w.get("commits") else None for w in work]
        return self._session_work[sid]

    def repo_log(self, tid):
        row = self.tasks[tid]
        codes = [row["project"], *project_codes(row["projects"])]
        codes.extend(e["old_value"] for e in self.events.get(tid, ()) if e["field"] == "project")
        repos = []
        for code in dict.fromkeys(c for c in codes if c):
            repo, confirmed = self.project_repo(code)
            if not confirmed:
                self._failed_tasks.add(tid)
            repos.append(repo)
        for agent in sorted(self.mention_agents[tid]):
            chat = sessions.chat_path(self.store, agent)
            if chat:
                repos.append(self.chat_repo(chat))
                if chat in self._failed_chats:
                    self._failed_tasks.add(tid)
        key = tuple(dict.fromkeys(r for r in repos if r))
        if key not in self._logs:
            merged = {}
            for repo in key:
                for commit in self.commits(repo):
                    merged.setdefault(commit.sha, commit)
            log = sorted(merged.values(), key=lambda c: c.at, reverse=True)
            if any(repo not in self._repo_commits for repo in key):
                self._failed_tasks.add(tid)
                return log
            self._logs[key] = log
            self._signed_tasks[key] = {task_id for commit in log for task_id in commit.tasks}
        self._task_keys[tid] = key
        return self._logs[key]

    def commits(self, repo: Path) -> list[gitwork.Commit]:
        if repo in self._repo_commits:
            return self._repo_commits[repo]
        if repo not in self._fallback:
            # This board calculation can afford one retry per repository.
            # Share the outcome across tasks, including an unconfirmed result.
            try:
                history = gitwork.commits(repo, snapshot=self._repo_commits, retry_once=True)
            except Exception:  # noqa: BLE001 — the statistics can still show non-Git work
                gitwork.mark_history_incomplete()
                history = []
            if repo in self._repo_commits:
                return history
            self._fallback[repo] = history
        return self._fallback[repo]

    def claims(self, chat, repo):
        if (chat, repo) not in self._claims:
            self._claims[chat, repo] = gitwork.dirty_claims(chat, repo)
        return self._claims[chat, repo]

    def competitors(self, repo):
        if repo not in self._competitors:
            paths = defaultdict(list)
            for agent in self.store.agents():
                cwd, filename = agent.get("cwd"), agent.get("_chat_path")
                if not cwd or not filename or not Path(cwd).is_absolute():
                    continue
                try:
                    matches = Path(cwd).resolve().is_relative_to(repo)
                except (OSError, RuntimeError):
                    continue
                chat = Path(filename)
                if matches and self.chat_repo(chat) == repo:
                    for path, claims in self.claims(chat, repo).items():
                        paths[path].extend(claims)
            self._competitors[repo] = paths
        return self._competitors[repo]
