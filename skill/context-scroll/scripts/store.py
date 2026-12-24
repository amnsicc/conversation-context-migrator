"""Local storage only. Callers supply real review/approval evidence; no model API."""
from contextlib import contextmanager
from datetime import datetime, timezone
from html import unescape
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import uuid
from urllib.parse import quote, unquote, urlsplit


def _load_catalog():
    spec = importlib.util.spec_from_file_location('context_scroll_catalog', Path(__file__).with_name('catalog.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


catalog = _load_catalog()


class StoreError(Exception):
    def __init__(self, message, code=3):
        super().__init__(message)
        self.code = code


def require(condition, message, code=2):
    if not condition:
        raise StoreError(message, code)


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def runtime_digest():
    folder = Path(__file__).parent
    return digest(encode({name: file_digest(folder/name) for name in
                          ('store.py', 'catalog.py', 'hooks.py', 'router.py', 'runtime.py')}))


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (ValueError, UnicodeError) as exc:
        raise StoreError('Invalid UTF-8 JSON: ' + str(path), 2) from exc
    require(isinstance(value, dict), 'Expected JSON object')
    return value


@contextmanager
def lock_file(path, timeout=3):
    # OS releases locks on process death; the persistent lock file is not a stale lock.
    f = path.open('a+b')
    try:
        # Byte-range locks can cover the first byte of an empty file. No contender
        # writes an initializer while another process holds that byte.
        deadline = time.monotonic() + timeout
        while True:
            try:
                f.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise StoreError('Archive is busy; retry after current operation', 3)
                time.sleep(0.03)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


class Store:
    def __init__(self, project, thread):
        p = Path(project)
        require(p.is_absolute() and p.is_dir(), 'Project must be an existing absolute directory')
        self.project = p.resolve()
        try:
            canonical = str(uuid.UUID(thread))
        except (ValueError, AttributeError) as exc:
            raise StoreError('Thread must be its exact UUID, not a title or path', 2) from exc
        require(thread == canonical, 'Use canonical lowercase thread UUID')
        self.thread = thread
        self.root = self.project / '上下文维护'
        self.home = self.root / thread
        self.state_path = self.home / '.状态/state.json'
        self.journal_path = self.home / '.状态/journal.json'
        self.project_baseline = self.root / '.状态/project-baseline.json'
        self.interruption_path = self.home / '.状态/interruption.json'
        self._fusion_write_guard = None

    def safe(self, path):
        path = Path(path)
        require(path.is_relative_to(self.root), 'Destination outside archive')
        parts = path.relative_to(self.project).parts
        require(all(part not in ('..', '.') for part in parts), 'Unsafe destination component')
        existing = self.project
        for part in parts:
            current = existing / part
            try:
                st = current.lstat()
            except FileNotFoundError:
                break
            require(not stat.S_ISLNK(st.st_mode) and not (
                getattr(st, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)),
                'Archive destinations must not be links/reparse points')
            existing = current
        # Windows non-strict resolution can observe a path crossing from absent
        # to present mid-call. Resolve the verified prefix and recheck created
        # paths at the existing mkdir/write boundaries.
        require(existing.resolve(strict=True).is_relative_to(self.project), 'Resolved destination outside project')
        return path

    def mkdir(self, path):
        self.safe(path).mkdir(parents=True, exist_ok=True)
        self.safe(path)

    def write(self, path, data):
        self.safe(path)
        self.mkdir(path.parent)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                temp = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            self.safe(path)
            guard = self._fusion_write_guard
            if guard is not None and guard[0] == path:
                self.replace_fusion_target(path, temp, guard[1], guard[2])
            else:
                os.replace(temp, path)
        finally:
            if temp is not None and temp.exists():
                temp.unlink()

    def load(self):
        if not self.safe(self.state_path).exists():
            return None
        s = read_json(self.state_path)
        require(s['thread_id'] == self.thread and Path(s['project_root']).samefile(self.project),
                'Stored archive identity mismatch', 3)
        return s

    def copy_material(self, source, target, large_allowed):
        self.mkdir(target.parent)
        temp = None
        size = 0
        hasher = hashlib.sha256()
        try:
            with source.open('rb') as incoming, tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                temp = Path(out.name)
                for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                    size += len(chunk)
                    require(large_allowed or size <= 5 * 1024 * 1024, 'Material grew beyond limit; ask user', 3)
                    hasher.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            self.safe(target)
            os.replace(temp, target)
            return size, hasher.hexdigest()
        finally:
            if temp is not None and temp.exists():
                temp.unlink()

    @contextmanager
    def locked(self):
        self.mkdir(self.root / '.locks')
        # Project index is shared: all mutations take project then thread lock in that order.
        with lock_file(self.safe(self.root / '.locks/project.lock')):
            with lock_file(self.safe(self.root / '.locks' / (self.thread + '.lock'))):
                yield

    def upgrade_pending(self):
        path = self.safe(self.root / '.升级/journal.json')
        return path.is_file() and read_json(path)['status'] == 'pending'

    def transaction_issues(self):
        found = {}
        if self.upgrade_pending():
            found['archive-upgrade'] = 'Archive upgrade pending recovery'
        if self.root.exists():
            for folder in self.root.iterdir():
                if folder.name.startswith('.') or not folder.is_dir():
                    continue
                self.safe(folder)
                try:
                    self.scan_fusion_transactions(folder, found)
                except (StoreError, OSError, ValueError, KeyError, TypeError) as exc:
                    found[folder.name] = 'Journal conflict: ' + str(exc)
                path = self.safe(folder / '.状态/journal.json')
                if path.exists():
                    try:
                        peer = Store(str(self.project), folder.name)
                        journal = read_json(path)
                        peer.validate_journal(journal)
                        if journal['status'] == 'pending':
                            found[folder.name] = 'Publication pending recovery'
                        else:
                            peer.verify_terminal(journal)
                    except (StoreError, OSError, ValueError, KeyError, TypeError) as exc:
                        found[folder.name] = 'Journal conflict: ' + str(exc)
        return found

    def scan_fusion_transactions(self, folder, found):
        owned = set()
        for kind, parent, layout in (
            ('distill', '.候选', '*/.发布快照'),
            ('inherit', '.继承/transactions', '*'),
        ):
            directory = self.safe(folder / parent)
            members = {path.parent for member in ('journal.json', 'started.json')
                       for path in directory.glob(f'{layout}/{member}')}
            for location in sorted(members):
                path = location / 'journal.json'
                peer = Store(str(self.project), folder.name)
                ref = path.parent.parent.name if kind == 'distill' else path.parent.name
                journal = peer.read_fusion_journal(kind, ref)
                if journal['status'] == 'pending':
                    found[folder.name] = f'{kind} pending recovery: {ref}'
                else:
                    peer.verify_fusion_terminal(journal)
                if journal['status'] != 'rolled_back':
                    op = journal['operations'][0]
                    owned.add(op['target'])
                    if journal['status'] == 'pending':
                        require(peer.file_hash(peer.root / op['target']) in (op['before'], op['after']),
                                'Pending immutable target was edited externally', 3)
        for parent, pattern in (('蒸馏单元', '蒸馏-*.md'), ('.继承/events', 'e-*.json')):
            for path in self.safe(folder / parent).glob(pattern):
                self.safe(path)
                require(path.relative_to(self.root).as_posix() in owned,
                        'Formal immutable target has no journal: ' + path.name, 3)

    def pending(self):
        return list(self.transaction_issues())

    def save_state(self, s):
        s['revision'] += 1
        s['updated_at'] = now()
        self.write(self.state_path, encode(s))

    def batch_dir(self, batch):
        require(isinstance(batch, str) and re.fullmatch(r'b-[0-9a-f]{32}', batch), 'Invalid batch ID')
        return self.safe(self.home / '.候选' / batch)

    def active(self, s, batch):
        self.batch_dir(batch)
        require(s is not None and s['batch_id'] == batch, 'Not the active batch', 3)
        require(s['status'] not in ('published', 'cancelled'), 'Batch already closed', 3)

    def interruption_active(self, s):
        """A state write alone does not close its unresolved publication transaction."""
        if not s:
            return False
        if s['status'] not in ('published', 'cancelled'):
            return True
        if s.get('unit_model') == 'incremental_v1':
            batch = s.get('batch_id')
            if batch is None and s.get('imported_handover') and not s['publications']:
                return False
            path = self.fusion_location('distill', batch) / 'journal.json'
            if not self.safe(path).is_file():
                require(not any(p['batch_id'] == batch for p in s['publications']),
                        'Published distillation has no journal', 3)
                return False
            journal = self.read_fusion_journal('distill', batch)
            if journal['status'] == 'pending':
                return True
            self.verify_fusion_terminal(journal)
            return False
        if self.thread not in self.transaction_issues():
            return False
        journal = read_json(self.safe(self.journal_path))
        require(journal.get('thread_id') == self.thread and journal.get('batch_id') == s['batch_id'],
                'Unresolved journal cannot be attributed to the current batch', 3)
        return True

    def queue_compaction(self, event, marker):
        # Only an immutable notification is created outside the main lock. A partial
        # record is a visible conflict, never permission to modify the archive.
        value = {'schema_version': '0.1', 'thread_id': self.thread,
                 'event': {k: event.get(k) for k in ('hook_event_name', 'turn_id', 'trigger', 'source')},
                 'marker': marker}
        key = digest(encode(value))
        receipt = self.safe(self.home / '.状态/compact-receipts' / (key + '.json'))
        # A delivery receipt proves processing, not that a later identity-poor
        # observation is the same compaction. SessionStart must be re-associated
        # against current metadata under lock. An unresolved Post needs this too.
        if (event.get('hook_event_name') == 'SessionStart' or
                receipt.exists() and read_json(receipt).get('identity_known') is not True):
            value['delivery_id'] = uuid.uuid4().hex  # notification ID, NOT a compaction identity
            key = digest(encode(value))
        path = self.safe(self.home / '.状态/compact-inbox' / (key + '.json'))
        self.mkdir(path.parent)
        try:
            with path.open('xb') as f:
                f.write(encode(value))
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            require(read_json(path) == value, 'Compaction notification conflict', 3)
        return key

    def pending_compactions(self):
        folder = self.safe(self.home / '.状态/compact-inbox')
        found = []
        if folder.exists():
            for path in sorted(folder.glob('*.json'), key=lambda p: (p.stat().st_mtime_ns, p.name)):
                self.safe(path)
                try:
                    value = read_json(path)
                    require(value.get('schema_version') == '0.1' and value.get('thread_id') == self.thread
                            and digest(encode(value)) == path.stem, 'Compaction notification identity/hash conflict', 3)
                    event = value['event']
                    require(isinstance(event, dict) and (event.get('hook_event_name') == 'PostCompact' or
                            event.get('hook_event_name') == 'SessionStart' and event.get('source') == 'compact'),
                            'Invalid compaction notification event', 3)
                    receipt = self.safe(self.home / '.状态/compact-receipts' / path.name)
                    if receipt.exists():
                        require(read_json(receipt).get('notification_sha256') == path.stem,
                                'Compaction notification receipt conflict', 3)
                        continue
                    found.append({'id': path.stem, 'notification': value})
                except (StoreError, OSError, KeyError, TypeError, ValueError) as exc:
                    found.append({'id': path.stem, 'error': str(exc)})
        return found

    def reconcile_compactions(self):
        # Only metadata; caller must hold project+thread locks. No Hook import is
        # required when store.py is used as a standalone file-loaded library.
        outputs = {}
        for item in self.pending_compactions():
            require('error' not in item, 'Compaction inbox conflict: ' + item.get('error', ''), 3)
            path, reminder = self.reminder_state()
            value = item['notification']
            result = self.apply_compaction(reminder, value['event'], value['marker'], item['id'])
            self.write(path, encode(reminder))
            self.write(self.home / '.状态/compact-receipts' / (item['id'] + '.json'),
                       encode({'notification_sha256': item['id'],
                               'identity_known': not reminder.get('cycle_uncertain', False), 'output': result}))
            outputs[item['id']] = result
        return outputs

    def reminder_state(self):
        store = self
        path = store.safe(store.home / '.状态/reminder.json')
        s = read_json(path) if path.exists() else {
            'schema_version': '0.1', 'thread_id': store.thread, 'cycle': 0,
            'skip_cycle': None, 'used': None, 'window': None, 'model': None,
            'health_at': None, 'health_warning': None, 'notice': None,
            'prepare_issued': False, 'organize_issued': False, 'open_turn': None,
            'pre_compact': None, 'post_compact': None, 'compactions': [], 'last_marker': None,
            'awaiting_compact_start': False, 'data_issue': None}
        require(s['thread_id'] == store.thread and s['schema_version'] == '0.1',
                'Reminder state identity/version conflict', 3)
        return path, s

    def pause_unknown_compaction(self, s, notification_id):
        s.update(cycle_uncertain=True, skip_cycle=None, used=None, window=None,
                 health_at=None, health_warning=None, notice=None, awaiting_compact_start=False)
        self.mark_compaction_interruption('compact_identity_missing', notification_id or uuid.uuid4().hex)
        reason = '收到压缩完成事件但无法核定周期，已停止；请检查事件并明确指示，不自动继续。' + '需要继续原工作时，请重新发送原文字和附件。'
        return {'continue': False, 'stopReason': reason, 'systemMessage': reason}

    def apply_compaction(self, s, event, marker, notification_id=None):
        store = self
        name = event['hook_event_name']
        marker_keys = s.setdefault('compact_marker_keys', {})
        previous_key = s.get('post_compact')
        if name == 'PostCompact':
            if not isinstance(event.get('turn_id'), str) or not event['turn_id'] or event.get('trigger') not in ('manual', 'auto'):
                return self.pause_unknown_compaction(s, notification_id)
            key = event['turn_id'] + ':' + event['trigger']
            if (marker in marker_keys and marker_keys[marker].startswith('log:')
                    and s.get('pre_compact') != key and key not in s['compactions']):
                # Same old marker alone cannot associate this new turn with log:A.
                return self.pause_unknown_compaction(s, notification_id)
            s['awaiting_compact_start'] = True
        elif s.get('pre_compact') and s['pre_compact'] not in s['compactions']:
            key = s['pre_compact']
            s['awaiting_compact_start'] = False
        elif s['awaiting_compact_start'] and (not marker or not s['last_marker'] or marker == s['last_marker']):
            key = s['post_compact']
            s['awaiting_compact_start'] = False
        elif marker and marker in marker_keys:
            key = marker_keys[marker]
            s['awaiting_compact_start'] = False
        elif marker:
            key = 'log:' + marker
            s['awaiting_compact_start'] = False
        else:
            return self.pause_unknown_compaction(s, notification_id)
        require(key is not None, 'Compaction cycle unavailable', 3)
        if key in s['compactions'] and (s.get('cycle_uncertain') or previous_key and previous_key != key):
            # A delayed old marker must not undo the current event's acknowledgement.
            reason = '收到已处理的旧压缩事件，保留当前周期与处理指示，不自动继续。'
            return {'continue': False, 'stopReason': reason, 'systemMessage': reason}
        if key in s['compactions']:
            if marker:
                marker_keys.setdefault(marker, key)
                s['last_marker'] = marker
            # Proven repeats cannot reopen a pause acknowledged for a later
            # unresolved delivery, or interrupt a batch started after this event.
            reason = '同次压缩事件已处理，保留当前周期与处理指示，不自动继续。'
            return {'continue': False, 'stopReason': reason, 'systemMessage': reason}
        if key not in s['compactions']:
            s['compactions'].append(key)
            s.update(cycle=s['cycle'] + 1, cycle_uncertain=False, skip_cycle=None, used=None, window=None,
                     health_at=None, health_warning=None, notice=None,
                     prepare_issued=False, organize_issued=False, open_turn=None)
        s['post_compact'] = key
        if marker:
            if marker not in marker_keys:
                marker_keys[marker] = key
            s['last_marker'] = marker
        active = self.mark_compaction_interruption(key)
        reason = ('压缩已结束，整理进度已保留，暂停等待指示。' if active else '压缩已结束，本周期跳过和提醒已重置。')
        reason += ' 不会自动继续原工作；需要时请重新发送原文字和附件。'
        return {'continue': False, 'stopReason': reason, 'systemMessage': reason}

    def mark_compaction_interruption(self, key, pause_notification=None):
        store = self
        state = store.load()
        active = store.interruption_active(state)
        if active:
            interruption = {'schema_version': '0.1', 'thread_id': store.thread, 'batch_id': state['batch_id'],
                'status': 'awaiting_user', 'compact_key': key, 'progress_status': state['status'],
                'candidate_directory': str(store.batch_dir(state['batch_id'])), 'reason': '整理途中发生压缩，停止并等待用户指示'}
            if pause_notification is not None:
                interruption['pause_notification'] = pause_notification
            if (not store.interruption_path.exists() or
                    (read_json(store.interruption_path).get('compact_key'), read_json(store.interruption_path).get('batch_id'),
                     read_json(store.interruption_path).get('pause_notification'))
                    != (key, state['batch_id'], pause_notification)):
                store.write(store.interruption_path, encode(interruption))
        return active

    def materials(self, s):
        path = self.batch_dir(s['batch_id']) / 'materials.json'
        return read_json(self.safe(path))

    def assign_stage(self, s, coverage):
        """Bind a batch to a compression stage; old unkeyed archives stay readable."""
        publications = s['publications'] if s else []
        latest = publications[-1] if publications else None
        key = coverage.get('stage_key')
        if key is None:
            require(not latest or 'stage_key' not in latest,
                    'Keyed stages require stage_key on every subsequent batch', 3)
            require('replace_batch' not in coverage, 'Replacement requires stage_key')
            return None  # Compatibility for pre-stage-7 callers, never used by the skill.
        require(isinstance(key, str) and key.strip(), 'stage_key must locate the actual stage boundary')
        _, reminder = self.reminder_state()
        require(not reminder.get('cycle_uncertain'), 'Resolve unknown compaction before assigning stage', 3)
        observed = reminder.get('post_compact')
        replacement = None
        number = (s['phase_number'] if s else 0) + 1
        if latest and latest.get('stage_key') == key:
            require(coverage['start'] == latest['stage_start'] and
                    coverage['previous_compaction'] == latest['previous_compaction'],
                    'Same-stage update must keep the full stage start/boundary', 3)
            require(not observed or observed == latest.get('observed_compaction'),
                    'A new observed compaction requires a new stage', 3)
            number = latest['phase_number']
            replacement = latest['batch_id']
        elif latest and coverage.get('replace_batch') is not None:
            require('stage_key' not in latest and coverage['replace_batch'] == latest['batch_id'],
                    'Legacy adoption must name the latest unkeyed publication', 3)
            old_coverage = read_json(self.safe(self.batch_dir(latest['batch_id']) / 'coverage.json'))
            require(coverage['start'] == old_coverage['start'] and
                    coverage['previous_compaction'] == old_coverage['previous_compaction'],
                    'Legacy adoption must preserve its stage coverage start/boundary', 3)
            number = latest['phase_number']
            replacement = latest['batch_id']
        else:
            require(not any(p.get('stage_key') == key for p in publications),
                    'Cannot reopen an older compression stage', 3)
            if latest and 'stage_key' in latest:
                require(coverage['previous_compaction'] is not None and
                        coverage['previous_compaction'] != latest['previous_compaction'],
                        'A new stage requires a distinct actual compaction boundary', 3)
                # Monitoring/guard can be off between batches: an unchanged Hook
                # observation does not disprove a later source-located compaction.
            require('replace_batch' not in coverage, 'No legacy publication to adopt', 3)
        return {'number': number, 'stage_key': key, 'replaces_batch': replacement,
                'observed_compaction': observed}

    @staticmethod
    def validate_bootstrap_coverage(coverage):
        confirmation = coverage.get('scope_confirmation')
        require(isinstance(confirmation, dict) and all(
            isinstance(confirmation.get(key), str) and confirmation[key].strip()
            for key in ('message_ref', 'user_text')),
            'Bootstrap requires an actual user message reference and scope text')
        sources = coverage.get('history_sources')
        gaps = coverage.get('known_gaps')
        require(isinstance(sources, list) and sources and isinstance(gaps, list) and gaps,
                'Bootstrap requires nonempty history source and gap lists')
        require(all(isinstance(gap, str) and gap.strip() for gap in gaps), 'Invalid bootstrap gap')
        for source in sources:
            if isinstance(source, str) and source.strip():
                continue
            require(isinstance(source, dict) and all(
                isinstance(source.get(key), str) and source[key].strip()
                for key in ('kind', 'locator', 'scope')), 'Invalid bootstrap history source')

    def assign_distillation(self, s, coverage):
        require(coverage.get('unit_model') == 'incremental_v1', 'Unknown unit model')
        self.check_source_coverage(coverage)
        if coverage.get('mode') == 'bootstrap':
            self.validate_bootstrap_coverage(coverage)
        require('stage_key' not in coverage and 'replace_batch' not in coverage,
                'Incremental coverage does not use stage replacement')
        require(all(key in coverage for key in ('previous_successful_anchor', 'previous_unit_id')),
                'Explicit incremental predecessor fields are required')
        publications = s['publications'] if s else []
        latest = publications[-1] if publications else None
        require(latest is None or latest.get('unit_model') == 'incremental_v1',
                'legacy_archive_requires_explicit_policy', 3)
        anchor = s['published_anchor'] if s else None
        previous = latest['unit_id'] if latest else None
        number = s.get('distill_number', 0) if s else 0
        require(type(number) is int and number == len(publications) and
                (not latest and anchor is None or latest and latest['number'] == number
                 and latest['anchor'] == anchor), 'Invalid successful distillation baseline', 3)
        if not latest and s and s.get('imported_handover'):
            from archive_upgrade import load_imported_predecessor
            imported = load_imported_predecessor(self)
            anchor, previous = imported['cutoff_ref'], imported['import_id']
            if anchor is None:
                self.validate_bootstrap_coverage(coverage)
        require(coverage['previous_successful_anchor'] == anchor and coverage['previous_unit_id'] == previous,
                'Incremental predecessor does not match the last successful publication', 3)
        require(all(isinstance(coverage.get(k), str) and coverage[k].strip() for k in ('start', 'end')),
                'Incremental coverage requires exact start and end locators')
        require(coverage['start'] != anchor and all(p['anchor'] != coverage['end'] for p in publications),
                'Incremental coverage must start after the successful cutoff and use a new cutoff', 3)
        compaction = coverage.get('previous_compaction')
        require('previous_compaction' in coverage and
                (compaction is None or isinstance(compaction, str) and compaction.strip()),
                'Previous compaction must be a source locator or null')
        require(coverage.get('host_thread', self.thread) == self.thread, 'Coverage host mismatch', 3)
        return {'number': number + 1, 'previous_unit_id': previous, 'previous_anchor': anchor,
                'target': f'蒸馏单元/蒸馏-{number + 1:03d}.md'}

    def check_source_coverage(self, coverage):
        if not any(k in coverage for k in ('source_thread', 'source_id', 'coverage_report')):
            return
        try:
            from conversation_history import verify_incremental
            verify_incremental(coverage, self.thread)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise StoreError('Invalid source coverage: ' + str(exc), 3) from exc

    def stage_number(self, s):
        published = next((p for p in s['publications'] if p['batch_id'] == s['batch_id']), None)
        if published:
            return published['phase_number']
        return s['stage_assignment']['number'] if s.get('stage_assignment') else s['phase_number'] + 1

    def snapshot(self, s):
        base = self.batch_dir(s['batch_id'])
        objects = {}
        for key, name in [('stage', 'stage.md'), ('handover', 'handover.md'), ('materials', 'materials.json')]:
            path = self.safe(base / name)
            require(path.is_file(), 'Candidate is incomplete: ' + key, 3)
            objects[key] = {'path': path.relative_to(self.home).as_posix(), 'sha256': digest(path.read_bytes())}
        if s.get('unit_model') == 'incremental_v1':
            path = self.safe(base / 'metadata.json')
            require(path.is_file(), 'Missing candidate metadata', 3)
            objects['metadata'] = {'path': path.relative_to(self.home).as_posix(), 'sha256': file_digest(path)}
        cov = read_json(self.safe(base / 'coverage.json'))
        require(cov == s['coverage'], 'Coverage changed outside store', 3)
        manifest = self.materials(s)
        for item in manifest['items']:
            path = self.safe(self.home / item['saved_path'])
            require(path.is_file() and file_digest(path) == item['sha256'], 'Saved material missing/changed', 3)
        identity = {'thread': self.thread, 'batch': s['batch_id'], 'coverage': cov,
                    'base_anchor': s['base_anchor'], 'objects': objects}
        if s.get('stage_assignment'):
            identity['stage_assignment'] = s['stage_assignment']
        result = {'objects': objects}
        if s.get('distill_assignment'):
            identity['distill_assignment'] = s['distill_assignment']
        if s.get('publication_plan'):
            plan = s['publication_plan']
            if s.get('unit_model') == 'incremental_v1':
                self.verify_artifacts(s, objects)
                result['publication_plan'] = plan
                identity['publication_plan'] = plan
                result['content_hash'] = digest(encode(identity))
                return result
            require(plan['source_objects'] == objects, 'Publication source changed; prepare again', 3)
            expected_targets = {'stage': f'阶段单元/阶段-{self.stage_number(s):03d}.md', 'handover': '接手单元.md'}
            # Published state increments phase_number, but the plan keeps this batch's actual number.
            published = next((p for p in s['publications'] if p['batch_id'] == s['batch_id']), None)
            if published:
                expected_targets['stage'] = f'阶段单元/阶段-{published["phase_number"]:03d}.md'
            for role in ('stage', 'handover'):
                item = plan['outputs'][role]
                require(item['target'] == expected_targets[role] and item['path'] ==
                        f'.候选/{s["batch_id"]}/.待发布/{role}.md', 'Invalid publication plan layout', 3)
                require(self.file_hash(self.home / item['path']) == item['sha256'], 'Prepared publication changed', 3)
            result['publication_plan'] = plan
            identity['publication_plan'] = plan
        result['content_hash'] = digest(encode(identity))
        return result

    def verify_candidate(self, s):
        current = self.snapshot(s)
        require(current == s['candidates'], 'Candidate changed; save again and repeat review/approval', 3)
        return current

    def invalidate(self, s):
        s.update(reviews={}, approval=None, status='drafting', candidates=None, publication_plan=None)

    def render_publication(self, text, source, target, peers):
        """Rebase supported Markdown links; refuse unsupported local HTML/link syntax.

        Top-level fenced/inline code stay literal; indented code is explicitly refused.
        This is a bounded scanner, not a general Markdown parser.
        """
        def reference_key(label):
            return ' '.join(unescape(re.sub(r'\\(.)', r'\1', label)).split()).casefold()

        # Conservatively include definition-shaped lines even in literal areas. A
        # possible shortcut reference inside another label is refused, never guessed.
        reference_labels = {reference_key(label) for label in re.findall(
            r'(?m)^[ \t>]*\[([^\[\]\r\n]+)\]:', text)}

        def rebase(url):
            drive_path = bool(re.match(r'^[A-Za-z]:[/\\]', url))
            if not url or url.startswith('#') or (urlsplit(url).scheme and not drive_path) or url.startswith('//'):
                return url
            parts = urlsplit(url if not drive_path else url[2:])
            require(not parts.query, 'Local link query unsupported; use a plain path', 3)
            path_text = (url[:2] if drive_path else '') + unquote(parts.path)
            path = (source.parent / path_text).resolve()
            path = peers.get(path, path)
            require(path in peers.values() or path.is_file(), 'Broken local publication link: ' + url, 3)
            # A Windows drive mismatch cannot be represented by a relative path.
            try:
                relative = os.path.relpath(path, target.parent).replace('\\', '/')
            except ValueError:
                relative = path.as_posix()
            return quote(relative, safe='/:@-._~') + ('#' + parts.fragment if parts.fragment else '')

        def prose(segment):
            require(not re.search(r'<[^>]+\b(?:href|src)\s*=', segment, re.I),
                    'Use Markdown links instead of HTML href/src before publication', 3)
            # Visit every unescaped '['; balanced labels cannot disappear from both a
            # replacement regex and its identically limited "coverage" counter.
            output = []
            cursor = 0
            while cursor < len(segment):
                char = segment[cursor]
                if char == '\\' and cursor + 1 < len(segment):
                    output.append(segment[cursor:cursor + 2])
                    cursor += 2
                    continue
                if char != '[':
                    output.append(char)
                    cursor += 1
                    continue
                end = cursor + 1
                depth = 1
                nested = False
                openings = [cursor]
                while end < len(segment) and depth:
                    if segment[end] == '\\' and end + 1 < len(segment):
                        end += 2
                        continue
                    if segment[end] == '[':
                        require(end == 0 or segment[end - 1] != '!',
                                'Active link/image inside a label unsupported; split into separate simple links before preparation', 3)
                        depth += 1
                        nested = True
                        openings.append(end)
                    elif segment[end] == ']':
                        depth -= 1
                        opening = openings.pop()
                        if depth:
                            suffix = segment[end + 1:end + 2]
                            require(suffix not in ('(', '[') and
                                    reference_key(segment[opening + 1:end]) not in reference_labels,
                                    'Active link/image inside a label unsupported; split into separate simple links before preparation', 3)
                    end += 1
                require(depth == 0, 'Unsupported unbalanced/multiline label; use a single-line label or escape brackets', 3)
                label = segment[cursor:end]
                tail = segment[end:]
                if tail.startswith('('):
                    link = re.match(r'\(([^\s()]+)([ \t]+"[^"\n]*")?\)', tail)
                    require(link is not None, 'Unsupported Markdown destination; encode spaces/parentheses in URL', 3)
                    output.append(label + '(' + rebase(link[1]) + (link[2] or '') + ')')
                    cursor = end + link.end()
                elif tail.startswith(':'):
                    require(not nested and re.fullmatch(r' {0,3}', segment[:cursor]) is not None,
                            'Reference definition in unsupported container/label; move to a plain single line', 3)
                    definition = re.fullmatch(r'(:[ \t]*)([^\s<>]+)([ \t]+"[^"\r\n]*")?([ \t]*(?:\r?\n)?)', tail)
                    require(definition is not None, 'Unsupported reference definition; use a single-line encoded URL', 3)
                    output.append(label + definition[1] + rebase(definition[2]) + (definition[3] or '') + definition[4])
                    cursor = len(segment)
                else:
                    # Plain/simple reference labels need no change. Nested non-inline
                    # structures could conceal an active inner link: fail visibly.
                    require(not nested, 'Nested reference/plain bracket structure unsupported; simplify before preparation', 3)
                    output.append(label)
                    cursor = end
            return ''.join(output)

        def inline(content):
            output = []
            start = cursor = 0
            while cursor < len(content):
                if content[cursor] == '\\' and cursor + 1 < len(content):
                    cursor += 2
                    continue
                if content[cursor] != '`':
                    cursor += 1
                    continue
                end = cursor
                while end < len(content) and content[end] == '`':
                    end += 1
                delimiter = content[cursor:end]
                closing = re.search(r'(?<!`)' + re.escape(delimiter) + r'(?!`)', content[end:])
                require(closing is not None, 'Unmatched/multiline inline code unsupported; escape backticks or use a fenced block', 3)
                stop = end + closing.end()
                output.extend((prose(content[start:cursor]), content[cursor:stop]))
                start = cursor = stop
            output.append(prose(content[start:]))
            return ''.join(output)

        fence = None
        result = []
        for line in text.splitlines(keepends=True):
            if fence:
                closing = re.match(r'^ {0,3}(`{3,}|~{3,})[ \t]*(?:\r?\n)?$', line)
                if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                    fence = None
                result.append(line)
            else:
                # Peel only explicit quote markers. Nested/list containers we cannot
                # distinguish from literal code must be refused rather than rewritten.
                quote_prefix = ''
                content = line
                while True:
                    marker = re.match(r'^ {0,3}>[ \t]?', content)
                    if not marker:
                        break
                    quote_prefix += marker[0]
                    content = content[marker.end():]
                require(not content.strip() or not re.match(r'^(?: {4}| {0,3}\t)', content),
                        'Indented code/container unsupported; convert to a top-level fenced code block before preparation', 3)
                opening = re.match(r'^ {0,3}(`{3,}|~{3,})', content)
                if opening:
                    require(not quote_prefix, 'Container code fence unsupported; use a top-level fenced block', 3)
                    fence = opening[1]
                    result.append(line)
                else:
                    result.append(quote_prefix + inline(content))
        require(fence is None, 'Unclosed code fence in candidate', 3)
        return ''.join(result).encode('utf-8')

    def catalog_baseline(self):
        catalog_path = self.root / '.状态/catalog.json'
        baseline_hash = self.file_hash(self.project_baseline)
        if baseline_hash is None:
            require(not self.safe(catalog_path).exists() and not self.safe(self.root / '项目目录.md').exists(),
                    'Untracked project directories or catalog', 3)
            for folder in self.safe(self.root).glob('*/.状态/state.json'):
                archive = read_json(self.safe(folder))
                require(archive.get('unit_model') == 'incremental_v1',
                        'legacy_archive_requires_explicit_policy', 3)
            return None, None
        baseline = read_json(self.safe(self.project_baseline))
        require(baseline.get('schema_version') in (catalog.SCHEMA, 'inheritance-2'),
                'legacy_archive_requires_explicit_policy', 3)
        require(self.file_hash(catalog_path) == baseline.get('catalog_sha256') and
                self.file_hash(self.root / '项目目录.md') == baseline.get('project_index_sha256'),
                'Published catalog or project directory changed', 3)
        try:
            value = catalog.validate_catalog(read_json(catalog_path))
            indexes = catalog.obj(baseline.get('chat_indexes'), 'baseline chat_indexes')
            require(catalog.path_key(value['project_root']) == catalog.path_key(str(self.project)) and
                    baseline['revision'] == value['revision'] and
                    set(indexes) == {c['directory_path'] for c in value['chats']},
                    'Catalog baseline identity mismatch', 3)
            for path, sha in indexes.items():
                catalog.match(sha, catalog.SHA, 'chat directory sha256')
                require(self.file_hash(self.root / path) == sha, 'Published chat directory changed', 3)
            for entry in value['chats']:
                handover = entry['handover']
                handover_path = self.root / entry['thread_id'] / '接手单元.md'
                require(self.file_hash(handover_path) == (handover['sha256'] if handover else None),
                        'Published handover changed', 3)
            if baseline['kind'] == 'upgrade':
                from archive_upgrade import verify_baseline
                verify_baseline(self, baseline, baseline_hash)
            else:
                owner = Store(str(self.project), baseline['thread_id'])
                journal = owner.read_fusion_journal(baseline['kind'], baseline['transaction_ref'])
                require(journal['status'] == 'committed' and
                        journal['operations'][-(2 if journal['kind'] == 'distill' else 1)]['after'] == baseline_hash,
                        'Project baseline has no matching transaction', 3)
                owner.verify_fusion_terminal(journal)
            for edge in value['edges']:
                receiver_project, _, receiver_thread = edge['receiver_chat_key'].partition(':')
                if receiver_project != value['project_id']:
                    continue
                peer = Store(str(self.project), receiver_thread)
                for event_id in edge['event_refs']:
                    peer.verify_indexed_event(event_id, edge)
        except (ValueError, TypeError, KeyError) as exc:
            raise StoreError('Invalid project baseline: ' + str(exc), 3) from exc
        return value, {'sha256': baseline_hash, 'revision': value['revision']}

    def event_path(self, event_id):
        return self.safe(self.home / '.继承/events' / catalog.event_filename(event_id))

    def verify_indexed_event(self, event_id, edge):
        path = self.event_path(event_id)
        require(path.is_file(), 'Indexed inheritance event is missing', 3)
        event = read_json(path)
        journal = self.read_fusion_journal('inherit', event['transaction_ref'])
        require(journal['status'] == 'committed' and journal['event_id'] == event_id and
                all(journal[k] == edge[k] for k in ('source_chat_key', 'receiver_chat_key')),
                'Indexed inheritance event contradicts its transaction', 3)
        self.verify_fusion_terminal(journal)

    def new_catalog(self, project_id=None):
        return {'schema_version': catalog.SCHEMA, 'revision': 0,
                'project_id': project_id or 'p-' + uuid.uuid4().hex,
                'project_root': str(self.project), 'chats': [], 'materials': [], 'edges': [], 'known_projects': []}

    def validate_metadata(self, meta):
        try:
            for role in ('chat', 'stage', 'handover'):
                entry = catalog.obj(meta.get(role), role)
                catalog.string(entry.get('summary'), 'summary', nullable=True)
                catalog.strings(entry.get('tags'), 'tags')
                if role == 'chat':
                    catalog.string(entry.get('title'), 'title')
                    catalog.strings(entry.get('keywords'), 'keywords')
            for m in catalog.array(meta.get('materials'), 'materials'):
                catalog.validate_material(m)
            catalog.unique([(m['material_id'], m['version_id']) for m in meta['materials']], 'material version')
            catalog.strings(meta.get('material_ids'), 'material_ids')
            catalog.array(meta.get('topic_handling'), 'topic_handling')
            require(catalog.strings(meta.get('source_refs'), 'source_refs'), 'Metadata needs source references')
        except ValueError as exc:
            raise StoreError(str(exc), 2) from exc
        return dict(meta, materials=[catalog.material_metadata(material) for material in meta['materials']])

    def chat_entry(self, value, updated):
        key = catalog.chat_key(value['project_id'], self.thread)
        entry = next((c for c in value['chats'] if c['chat_key'] == key), None)
        if entry is None:
            entry = catalog.empty_chat(value['project_id'], self.thread, updated)
            value['chats'].append(entry)
        entry['updated_at'] = updated
        return entry

    def distill_targets(self, assignment):
        return {'stage': f'{self.thread}/{assignment["target"]}', 'handover': f'{self.thread}/接手单元.md',
                'chat_directory': f'{self.thread}/对话目录.md', 'project_directory': '项目目录.md',
                'catalog': '.状态/catalog.json'}

    def prepared_directory(self, s, generation):
        require(isinstance(generation, str) and re.fullmatch(r'[0-9a-f]{32}', generation),
                'Invalid prepared generation', 3)
        return self.batch_dir(s['batch_id']) / '.待发布' / generation

    def artifact_layout(self, s, generation):
        base = f'.候选/{s["batch_id"]}'
        prepared = self.prepared_directory(s, generation).relative_to(self.home).as_posix()
        specs = [(role, target, f'{prepared}/{role}', 'stage' if role == 'stage' else 'handover')
                 for role, target in self.distill_targets(s['distill_assignment']).items()]
        specs.extend((key, None, f'{base}/{filename}', 'stage') for key, filename in
                     [('metadata', 'metadata.json'), ('materials', 'materials.json'), ('coverage', 'coverage.json')])
        for index, material in enumerate(self.materials(s)['items']):
            specs.append((f'material_copy_{index}', None, material['saved_path'], 'stage'))
        return specs

    def verify_artifacts(self, s, objects):
        plan = s['publication_plan']
        require(plan['source_objects'] == objects, 'Publication source changed; prepare again', 3)
        generation = plan.get('generation')
        layout = self.artifact_layout(s, generation)
        artifacts = plan['artifacts']
        require(len(artifacts) == len(layout), 'Publication artifact count changed', 3)
        for item, (artifact_id, target, local, owner) in zip(artifacts, layout):
            require((item['artifact_id'], item['target'], item['path'], item['semantic_owner']) ==
                    (artifact_id, target, local, owner) and self.file_hash(self.home / local) == item['sha256'],
                    'Prepared publication artifact changed: ' + artifact_id, 3)
        manifest = self.prepared_directory(s, generation) / 'artifacts.json'
        require(plan.get('manifest_path') == manifest.relative_to(self.home).as_posix(),
                'Invalid artifact manifest path', 3)
        require(self.file_hash(manifest) == digest(encode(artifacts)), 'Artifact manifest changed', 3)

    def prepare_distillation(self, s):
        batch = s['batch_id']
        base = self.batch_dir(batch)
        value, baseline = self.catalog_baseline()
        old_plan = s.get('publication_plan')
        if old_plan and old_plan['baseline'] == baseline:
            return {'status': s['status'], 'batch_id': batch, 'candidates': s['candidates'], 'unchanged': True}
        if value is None:
            value = self.new_catalog()
        assignment = self.assign_distillation(s, s['coverage'])
        require(assignment == s['distill_assignment'], 'Incremental assignment changed', 3)
        self.verify_distill_formal(s, value)
        targets = self.distill_targets(assignment)
        peers = {(base / f'{role}.md').resolve(): (self.root / targets[role]).resolve()
                 for role in ('stage', 'handover')}
        outputs = {}
        for role in ('stage', 'handover'):
            source = self.safe(base / f'{role}.md')
            outputs[role] = self.render_publication(source.read_bytes().decode('utf-8'), source,
                                                    self.safe(self.root / targets[role]), peers)
        meta = self.validate_metadata(read_json(self.safe(base / 'metadata.json')))
        chat = self.chat_entry(value, s['updated_at'])
        for field in ('title', 'summary', 'tags', 'keywords'):
            chat[field] = meta['chat'][field]
        material_index = {(m['material_id'], m['version_id']): m for m in value['materials']}
        copied = {m['saved_path']: m for m in self.materials(s)['items']}
        for material in meta['materials']:
            key = (material['material_id'], material['version_id'])
            existing = material_index.get(key)
            identity_fields = ('source_path', 'saved_path', 'sha256', 'bytes')
            require(existing is None or all(existing[k] == material[k] for k in identity_fields),
                    'A material version cannot change its bytes or location', 3)
            if material['saved_path'] is not None and existing is None:
                entry = copied.get(material['saved_path'].removeprefix(self.thread + '/'))
                require(entry and material['saved_path'].startswith(self.thread + '/') and
                        entry['sha256'] == material['sha256'] and entry['bytes'] == material['bytes'] and
                        entry['original_path'] == material['source_path'],
                        'Material copy must match the saved manifest', 3)
            material_index[key] = material
        registered = {m['saved_path'] for m in meta['materials']}
        require(all(f'{self.thread}/{path}' in registered for path in copied),
                'Every saved copy needs registered metadata', 3)
        value['materials'] = list(material_index.values())
        chat['material_ids'] = list(dict.fromkeys(chat['material_ids'] + meta['material_ids']))
        common = {'coverage_end': s['coverage']['end']}
        chat['distill_units'].append(dict(common, **{k: assignment[k] for k in ('number', 'previous_unit_id')},
                                          **{k: meta['stage'][k] for k in ('summary', 'tags')},
                                          unit_id=batch, path=targets['stage'], sha256=digest(outputs['stage']),
                                          coverage_start=s['coverage']['start']))
        chat['handover'] = dict(common, **{k: meta['handover'][k] for k in ('summary', 'tags')},
                                unit_id='handover-' + batch, publication_batch=batch,
                                path=targets['handover'], sha256=digest(outputs['handover']))
        chat['pending_since_publication'] = []
        value['revision'] += 1
        try:
            directories = catalog.render_directories(value, chat['chat_key'])
        except ValueError as exc:
            raise StoreError(str(exc), 2) from exc
        outputs.update(chat_directory=directories[targets['chat_directory']],
                       project_directory=directories[targets['project_directory']], catalog=encode(value))
        # Keep the old plan intact until the new generation and its manifest are durable.
        generation = uuid.uuid4().hex
        artifacts = []
        for artifact_id, target, local, owner in self.artifact_layout(s, generation):
            path = self.home / local
            if target is not None:
                self.write(path, outputs[artifact_id])
            artifacts.append({'artifact_id': artifact_id, 'target': target, 'path': local,
                              'sha256': self.file_hash(path), 'semantic_owner': owner})
        manifest = self.prepared_directory(s, generation) / 'artifacts.json'
        self.write(manifest, encode(artifacts))
        source_objects = s['candidates']['objects']
        self.invalidate(s)
        s['publication_plan'] = {'baseline': baseline, 'source_objects': source_objects, 'artifacts': artifacts,
                                 'generation': generation, 'manifest_path': manifest.relative_to(self.home).as_posix()}
        s['candidates'] = self.snapshot(s)
        s['status'] = 'reviewing'
        self.save_state(s)
        return {'status': s['status'], 'batch_id': batch, 'candidates': s['candidates']}

    def previous_handover_hash(self, s):
        if s['publications']:
            return s['publications'][-1]['formal_hashes']['接手单元.md']
        if s.get('imported_handover'):
            from archive_upgrade import load_imported_predecessor
            return load_imported_predecessor(self)['sha256']
        return None

    def verify_distill_formal(self, s, value):
        publications = s['publications']
        for publication in publications:
            self.verify_fusion_terminal(self.read_fusion_journal('distill', publication['batch_id']))
        handover = self.home / '接手单元.md'
        expected = self.previous_handover_hash(s)
        require(self.file_hash(handover) == expected, 'Formal handover changed', 3)
        path = self.home / s['distill_assignment']['target']
        require(self.file_hash(path) is None, 'Incremental unit target already exists', 3)
        directory = self.home / '对话目录.md'
        if not value or not any(c['thread_id'] == self.thread for c in value['chats']):
            require(self.file_hash(directory) is None, 'Untracked chat directory', 3)

    @staticmethod
    def check_reviewer_identity(value):
        require(isinstance(value, str) and value and value.isprintable() and
                not any(char.isspace() for char in value), 'Invalid reviewer identity')
        try:
            parsed = uuid.UUID(value)
        except ValueError:
            return
        require(str(parsed) == value, 'Use canonical reviewer UUID')

    def check_artifact_coverage(self, s, review):
        role = review.get('role')
        require(role in ('stage', 'handover'), 'Invalid review role')
        required = {a['artifact_id']: a['sha256'] for a in s['publication_plan']['artifacts']
                    if a['semantic_owner'] == role}
        reports = review.get('supporting_reports', [])
        require(isinstance(reports, list) and len(reports) <= 2, 'Invalid supporting reports', 3)
        covered = {}
        self.check_reviewer_identity(review.get('reviewer_id'))
        identities = {review['reviewer_id']}
        for report in [review, *reports]:
            if report is not review:
                require(isinstance(report, dict) and report.get('role') == 'support' and
                        report.get('main_role') == role and report.get('verdict') == 'pass' and
                        report.get('content_hash') == review['content_hash'] and
                        report.get('thread_id') == self.thread and report.get('batch_id') == s['batch_id'],
                        'Supporting review identity or content hash mismatch', 3)
                self.check_reviewer_identity(report.get('reviewer_id'))
                for key in ('message_ref', 'capacity_reason', 'scope', 'summary'):
                    require(isinstance(report.get(key), str) and report[key].strip(),
                            'Supporting review lacks ' + key, 3)
                require(report['reviewer_id'] not in identities, 'Duplicate supporting reviewer', 3)
                identities.add(report['reviewer_id'])
            spans = report.get('covered_artifacts')
            require(isinstance(spans, list) and (report is review or spans), 'Review artifact coverage is required', 3)
            for item in spans:
                require(isinstance(item, dict) and isinstance(item.get('artifact_id'), str),
                        'Invalid artifact coverage', 3)
                key = item['artifact_id']
                require(key not in covered and key in required and item.get('sha256') == required[key],
                        'Stale, duplicate or out-of-role artifact coverage', 3)
                covered[key] = item['sha256']
            if report is review and review.get('verdict') == 'pass':
                require(role in covered, 'The main reviewer must review its own document artifact', 3)
        require(review.get('verdict') != 'pass' or covered == required,
                'Passing main review must account for all assigned artifacts', 3)

    def prepare_publication(self, s, arg):
        self.verify_candidate(s)
        if s.get('unit_model') == 'incremental_v1':
            return self.prepare_distillation(s)
        base = self.batch_dir(s['batch_id'])
        destinations = {'stage': f'阶段单元/阶段-{self.stage_number(s):03d}.md', 'handover': '接手单元.md'}
        peers = {(base / (role + '.md')).resolve(): (self.home / target).resolve()
                 for role, target in destinations.items()}
        rendered = {role: self.render_publication((base / (role + '.md')).read_bytes().decode('utf-8'),
                     base / (role + '.md'), self.home / target, peers) for role, target in destinations.items()}
        plan = {'source_objects': s['candidates']['objects'], 'outputs': {role: {
            'path': f'.候选/{s["batch_id"]}/.待发布/{role}.md', 'target': destinations[role],
            'sha256': digest(data)} for role, data in rendered.items()}}
        if s.get('publication_plan') == plan:
            return {'status': s['status'], 'batch_id': s['batch_id'], 'candidates': s['candidates'], 'unchanged': True}
        self.revision(s, arg)
        for role, data in rendered.items():
            self.write(self.home / plan['outputs'][role]['path'], data)
        self.invalidate(s)
        s['publication_plan'] = plan
        s['candidates'] = self.snapshot(s)
        s['status'] = 'reviewing'
        self.save_state(s)
        return {'status': s['status'], 'batch_id': s['batch_id'], 'candidates': s['candidates']}

    def revision(self, s, arg):
        require(arg.get('revision_mode', 'autonomous') in ('user', 'autonomous'), 'Invalid revision mode')
        reviewed_content = s['reviews'] or (s.get('unit_model') and s.get('reviewed_content'))
        if reviewed_content and arg.get('revision_mode', 'autonomous') == 'autonomous':
            require(s['revision_rounds'] < 2, 'Two autonomous revision rounds used; ask user', 3)
            s['revision_rounds'] += 1
        if arg.get('revision_mode') == 'user':
            instruction = read_json(arg['instruction_file']) if arg.get('instruction_file') else {}
            require(all(isinstance(instruction.get(k), str) and instruction[k].strip()
                        for k in ('message_ref', 'user_text')), 'User revision instruction required')
            self.record_hash(instruction, self.batch_dir(s['batch_id']) / ('instruction-' + uuid.uuid4().hex + '.json'))

    def evidence(self, s, value, kind, *, check_current_baseline=True):
        require(value.get('thread_id') == self.thread and value.get('batch_id') == s['batch_id'],
                'Evidence thread/batch mismatch', 3)
        require(value.get('content_hash') == self.verify_candidate(s)['content_hash'], 'Evidence is stale', 3)
        require(isinstance(value.get('message_ref'), str) and value['message_ref'].strip(),
                'Real source message_ref is required')
        # No inference from prose containing the word "pass". The caller attests provenance.
        if s.get('unit_model') == 'incremental_v1':
            require(s.get('publication_plan'), 'Freeze all artifacts before review or approval', 3)
            if check_current_baseline:
                require(s['publication_plan']['baseline'] == self.catalog_baseline()[1],
                        'Publication baseline changed; prepare and review again', 3)
            if kind == 'review':
                self.check_artifact_coverage(s, value)
        if kind == 'approval':
            require(value.get('decision') == 'approve' and value.get('scope') == 'both',
                    'Explicit approval of both candidates is required')
            require(isinstance(value.get('user_text'), str) and value['user_text'].strip(), 'Original user approval text required')
        else:
            require(value.get('role') in ('stage', 'handover'), 'Invalid review role')
            require(value.get('verdict') in ('pass', 'revise', 'insufficient'), 'Invalid review verdict')
            require(isinstance(value.get('reviewer_id'), str) and value['reviewer_id'].strip(), 'Reviewer ID required')
            require(isinstance(value.get('summary'), str) and value['summary'].strip(), 'Review summary required')

    def record_hash(self, value, path):
        data = encode(value)
        self.write(path, data)
        return {'path': path.relative_to(self.home).as_posix(), 'sha256': digest(data)}

    def check_record(self, record):
        path = self.safe(self.home / record['path'])
        require(path.is_file() and digest(path.read_bytes()) == record['sha256'], 'Evidence file missing/changed', 3)
        return read_json(path)

    def passing_reviews(self, s, *, check_current_baseline=True):
        require(set(s['reviews']) == {'stage', 'handover'}, 'Two reviews required', 3)
        ids = []
        supporting_ids = []
        for role, rec in s['reviews'].items():
            review = self.check_record(rec)
            self.evidence(s, review, 'review', check_current_baseline=check_current_baseline)
            require(review['role'] == role and review['verdict'] == 'pass', 'Both reviews must pass', 3)
            ids.append(review['reviewer_id'])
            if s.get('unit_model'):
                supporting_ids.extend(r['reviewer_id'] for r in review.get('supporting_reports', []))
        require(ids[0] != ids[1], 'Two distinct reviewers required', 3)
        require(len(supporting_ids) <= 2 and len(set(ids + supporting_ids)) == 2 + len(supporting_ids),
                'Supporting reviewers must be distinct, with at most two supporting roles', 3)

    def ready(self, s):
        if s.get('unit_model'):
            self.check_source_coverage(s['coverage'])
        snap = self.verify_candidate(s)
        self.passing_reviews(s)
        require(s['approval'] is not None, 'User approval required', 3)
        self.evidence(s, self.check_record(s['approval']), 'approval')
        return snap

    def status(self, s):
        issues = self.transaction_issues()
        pending = list(issues)
        result = {'status': s['status'] if s else 'idle', 'state': s, 'pending_publications': pending}
        if not pending and (self.safe(self.root / '.状态/catalog.json').exists() or
                            s and s.get('unit_model') and s['publications']):
            try:
                self.catalog_baseline()
            except (StoreError, OSError) as exc:
                issues[self.thread] = 'Journal conflict: ' + str(exc)
                pending.append(self.thread)
        result['transaction_issues'] = issues
        if not pending and s and s.get('imported_handover') and not s['publications']:
            from archive_upgrade import load_imported_predecessor
            result['imported_predecessor'] = load_imported_predecessor(self)
        if self.safe(self.interruption_path).exists():
            interruption = read_json(self.interruption_path)
            result['interruption'] = interruption
            if interruption.get('status') == 'awaiting_user':
                result['status'] = 'interrupted'
        if self.thread in pending:
            result['status'] = 'journal_conflict' if issues[self.thread].startswith('Journal conflict:') else 'publishing'
        if result.get('interruption', {}).get('status') == 'awaiting_user':
            result['status'] = 'interrupted'
        result['pending_compactions'] = self.pending_compactions()
        if result['pending_compactions']:
            result['status'] = 'compaction_pending'
        if s and s.get('candidates'):
            try:
                self.verify_candidate(s)
                result['candidate_integrity'] = True
            except (StoreError, OSError):
                result['candidate_integrity'] = False
        return result

    def execute(self, operation, **arg):
        # Read-only status does not create an archive for an unused project.
        if operation == 'status' and not self.root.exists():
            return self.status(None)
        with self.locked():
            s = self.load()
            pending = self.pending()
            if operation == 'status':
                return self.status(s)
            require(not self.upgrade_pending(), 'Recover pending archive upgrade first')
            if operation == 'ack-interruption':
                self.batch_dir(arg['batch'])
                require(s is not None and s['batch_id'] == arg['batch'], 'Not the active batch', 3)
                require(self.interruption_active(s), 'Batch already closed', 3)
                self.reconcile_compactions()
                interruption = read_json(self.safe(self.interruption_path))
                instruction = read_json(arg['instruction_file'])
                require(interruption.get('batch_id') == s['batch_id'] and interruption.get('status') == 'awaiting_user',
                        'No matching interruption to acknowledge', 3)
                require(instruction.get('decision') == 'resume_after_compaction' and instruction.get('message_ref')
                        and instruction.get('user_text'), 'Explicit post-compaction instruction required', 3)
                reminder_path = self.safe(self.home / '.状态/reminder.json')
                if reminder_path.exists():
                    reminder = read_json(reminder_path)
                    if reminder.get('cycle_uncertain'):
                        reminder.update(cycle_uncertain=False, skip_cycle=None, used=None, window=None,
                                        health_at=None, notice=None, prepare_issued=False, organize_issued=False)
                        self.write(reminder_path, encode(reminder))
                interruption.update(status='acknowledged', instruction=instruction)
                self.write(self.interruption_path, encode(interruption))
                return {'status': s['status'], 'batch_id': s['batch_id']}
            # Reconcile metadata only; the resulting awaiting_user marker below still
            # forbids business writes/recovery until an explicit acknowledgement.
            self.reconcile_compactions()
            if self.safe(self.interruption_path).exists():
                require(read_json(self.interruption_path).get('status') != 'awaiting_user',
                        'Compaction interrupted work; wait for explicit user instruction', 3)
            if operation == 'recover':
                return self.recover(arg['batch'], arg.get('mode', 'complete'))
            require(not pending, 'Pending publication must be recovered first: ' + ','.join(pending), 3)
            batch = arg.get('batch')
            if operation == 'begin':
                require(s is None or s['status'] in ('published', 'cancelled'), 'Finish or cancel current batch first', 3)
                coverage = read_json(arg['coverage_file'])
                require(all(k in coverage for k in ('start', 'end', 'previous_compaction', 'original_visibility')),
                        'Coverage requires start/end/previous_compaction/original_visibility')
                require(all(isinstance(coverage[k], str) and coverage[k].strip() for k in ('start', 'end', 'original_visibility')),
                        'Coverage locators and visibility must be nonempty strings')
                if arg.get('protect_compaction'):
                    reminder_path = self.safe(self.home / '.状态/reminder.json')
                    require(not reminder_path.exists() or not read_json(reminder_path).get('cycle_uncertain'),
                            'Resolve unknown compaction before starting a protected batch', 3)
                mode = coverage.get('mode', 'continuous')
                require(mode in ('continuous', 'first_visible', 'bootstrap'), 'Unknown coverage mode')
                model = coverage.get('unit_model')
                require(model in (None, 'incremental_v1'), 'Unknown unit model')
                if mode == 'bootstrap' and model is None:
                    confirmation = coverage.get('scope_confirmation')
                    require(coverage.get('history_sources') and coverage.get('known_gaps') and
                            isinstance(confirmation, dict) and confirmation.get('message_ref') and
                            confirmation.get('user_text'),
                            'Bootstrap coverage needs history sources, gaps and actual user scope confirmation', 2)
                assignment = None
                distill = None
                if model == 'incremental_v1':
                    old_archive = self.project / '对话上下文迁移'
                    instruction = coverage.get('legacy_archive_instruction')
                    if instruction is not None:
                        require(isinstance(instruction, dict) and instruction.get('decision') == 'leave_in_place'
                                and all(isinstance(instruction.get(key), str) and instruction[key].strip()
                                        for key in ('message_ref', 'user_text')),
                                'Keeping the legacy archive requires a recorded user instruction')
                    if old_archive.exists() or old_archive.is_symlink():
                        require(instruction is not None,
                                'Legacy archive found: preview upgrade or explicitly keep it and start a new-format batch', 3)
                    require(s is None or s.get('unit_model') == model,
                            'legacy_archive_requires_explicit_policy', 3)
                    self.catalog_baseline()
                    _, reminder = self.reminder_state()
                    require(not reminder.get('cycle_uncertain'), 'Resolve unknown compaction before assigning distillation', 3)
                    distill = self.assign_distillation(s, coverage)
                else:
                    require(not self.safe(self.root / '.状态/catalog.json').exists() and not any(
                        read_json(self.safe(p)).get('unit_model') == 'incremental_v1'
                        for p in self.safe(self.root).glob('*/.状态/state.json')),
                        'Incremental archive requires explicit incremental coverage', 3)
                    assignment = self.assign_stage(s, coverage)
                parent = arg.get('forked_from')
                if parent:
                    require(str(uuid.UUID(parent)) == parent and parent != self.thread, 'Invalid fork parent')
                if s:
                    require(parent is None or parent == s['forked_from'], 'Fork identity cannot be changed', 3)
                else:
                    s = {'schema_version': '0.1', 'revision': 0, 'project_root': str(self.project),
                         'thread_id': self.thread, 'forked_from': parent, 'published_anchor': None,
                         'publications': [], 'phase_number': 0}
                batch = 'b-' + uuid.uuid4().hex
                base = self.batch_dir(batch)
                self.write(base / 'coverage.json', encode(coverage))
                self.write(base / 'materials.json', encode({'items': []}))
                s.update(batch_id=batch, coverage=coverage, revision_rounds=0, interruption=None,
                         base_anchor=s['published_anchor'], protect_compaction=bool(arg.get('protect_compaction')),
                         stage_assignment=assignment)
                if distill:
                    s['reviewed_content'] = False
                    s.update(unit_model=model, distill_assignment=distill, distill_number=s.get('distill_number', 0))
                self.invalidate(s)
                self.save_state(s)
                result = {'status': s['status'], 'batch_id': batch, 'candidate_directory': str(base),
                          'stage_assignment': assignment}
                if distill:
                    result['distill_assignment'] = distill
                return result
            if operation == 'publish' and s:
                previous = next((p for p in s['publications'] if p['batch_id'] == batch), None)
                if previous:
                    if previous.get('unit_model') == 'incremental_v1':
                        self.verify_fusion_terminal(self.read_fusion_journal('distill', batch))
                        self.catalog_baseline()
                        latest = s['publications'][-1]
                        require(self.file_hash(self.home / '接手单元.md') == latest['formal_hashes']['接手单元.md'],
                                'Formal handover changed', 3)
                    return {'status': 'published', 'batch_id': batch, 'publication': previous, 'already_published': True}
            self.active(s, batch)
            base = self.batch_dir(batch)
            if operation == 'prepare-publication':
                return self.prepare_publication(s, arg)
            if operation == 'cancel':
                require(isinstance(arg.get('reason'), str) and arg['reason'].strip(), 'Cancellation reason required')
                s.update(status='cancelled', approval=None, interruption=arg['reason'])
            elif operation == 'save-material':
                source = Path(arg['source']).resolve(strict=True)
                require(source.is_file(), 'Material source must be a file')
                require(isinstance(arg.get('purpose'), str) and arg['purpose'].strip(), 'Material purpose required')
                limit = 5 * 1024 * 1024
                if source.stat().st_size > limit:
                    ref = arg.get('large_approval_file')
                    require(ref is not None, 'Material exceeds 5 MiB trial limit; ask user and supply --large-approval-file', 3)
                    approved = read_json(ref)
                    require(approved.get('decision') == 'copy_material' and approved.get('source') == str(source)
                            and approved.get('message_ref') and approved.get('user_text'), 'Specific large-file approval required')
                self.revision(s, arg)
                name = 'm-' + uuid.uuid4().hex + source.suffix[:16]
                saved = self.safe(self.home / '材料' / name)
                size, sha = self.copy_material(source, saved, bool(arg.get('large_approval_file')))
                items = self.materials(s)
                entry = {'original_path': str(source), 'saved_path': saved.relative_to(self.home).as_posix(),
                         'purpose': arg['purpose'], 'bytes': size, 'sha256': sha,
                         'large_copy_approval': read_json(arg['large_approval_file']) if arg.get('large_approval_file') else None}
                items['items'].append(entry)
                self.write(base / 'materials.json', encode(items))
                if s.get('unit_model'):
                    s['reviewed_content'] = False
                self.invalidate(s)
            elif operation == 'save-candidate':
                stage = Path(arg['stage']).read_bytes()
                handover = Path(arg['handover']).read_bytes()
                require(stage.strip() and handover.strip(), 'Both candidates must have content')
                try:
                    stage.decode('utf-8'); handover.decode('utf-8')
                except UnicodeError as exc:
                    raise StoreError('Candidates must be UTF-8', 2) from exc
                metadata = None
                if s.get('unit_model') == 'incremental_v1':
                    require(arg.get('metadata'), 'Incremental candidate requires metadata')
                    metadata = encode(self.validate_metadata(read_json(arg['metadata'])))
                else:
                    require(not arg.get('metadata'), 'Metadata requires incremental coverage')
                previous = s.get('candidates')
                # Identical resave is idempotent, including preserving valid reviews.
                identical = previous and previous['objects']['stage']['sha256'] == digest(stage) and previous['objects']['handover']['sha256'] == digest(handover)
                if identical and (metadata is None or
                                  previous['objects']['metadata']['sha256'] == digest(metadata)):
                    try:
                        self.verify_candidate(s)
                        return {'status': s['status'], 'batch_id': batch, 'candidates': previous, 'unchanged': True}
                    except StoreError:
                        pass
                self.revision(s, arg)
                self.write(base / 'stage.md', stage)
                self.write(base / 'handover.md', handover)
                if metadata is not None:
                    self.write(base / 'metadata.json', metadata)
                    s['reviewed_content'] = False
                self.invalidate(s)
                s['candidates'] = self.snapshot(s)
                s['status'] = 'reviewing'
            elif operation == 'record-review':
                review = read_json(arg['review_file'])
                self.evidence(s, review, 'review')
                role = review['role']
                other = s['reviews'].get('handover' if role == 'stage' else 'stage')
                if other:
                    require(self.check_record(other)['reviewer_id'] != review['reviewer_id'], 'Reviewers must be different', 3)
                rec = self.record_hash(review, base / ('review-' + role + '-' + uuid.uuid4().hex + '.json'))
                s['reviews'][role] = rec
                if s.get('unit_model'):
                    s['reviewed_content'] = True
                s['approval'] = None
                verdicts = [self.check_record(r)['verdict'] for r in s['reviews'].values()]
                s['status'] = 'needs_revision' if any(v != 'pass' for v in verdicts) else ('awaiting_approval' if len(verdicts) == 2 else 'reviewing')
            elif operation == 'record-approval':
                require(s['status'] == 'awaiting_approval', 'Both reviews must pass before approval', 3)
                if s.get('unit_model'):
                    self.passing_reviews(s)
                approval = read_json(arg['approval_file'])
                self.evidence(s, approval, 'approval')
                s['approval'] = self.record_hash(approval, base / ('approval-' + uuid.uuid4().hex + '.json'))
            elif operation == 'publish':
                return self.publish(s)
            else:
                raise StoreError('Unknown operation', 2)
            self.save_state(s)
            return {'status': s['status'], 'batch_id': batch, 'candidates': s['candidates']}

    def file_hash(self, path):
        path = self.safe(path)
        return file_digest(path) if path.exists() else None

    def publish(self, s):
        snap = self.ready(s)
        if s.get('unit_model') == 'incremental_v1':
            return self.publish_distillation(s, snap)
        batch = s['batch_id']
        base = self.batch_dir(batch)
        # Detect user edits to existing formal files before overwriting them.
        for old in s['publications'][-1:]:
            for rel, expected in old['formal_hashes'].items():
                require(self.file_hash(self.home / rel) == expected, 'Formal file changed; reconcile before publishing', 3)
        # The shared index is owned by the project, never by one chat's stale snapshot.
        if self.safe(self.project_baseline).exists():
            baseline = read_json(self.project_baseline)
            require(baseline.get('schema_version') == '0.1' and
                    self.file_hash(self.root / '项目目录.md') == baseline.get('index_sha256'),
                    'Project index changed; reconcile before publishing', 3)
        else:
            require(not (self.root / '项目目录.md').exists(), 'Project index has no committed baseline; reconcile first', 3)
        if not s['publications']:
            require(not (self.home / '对话目录.md').exists(), 'Chat index has no committed baseline; reconcile first', 3)
        else:
            require('对话目录.md' in s['publications'][-1]['formal_hashes'],
                    'Legacy chat index has no committed baseline; reconcile first', 3)
        number = self.stage_number(s)
        stage_rel = f'阶段单元/阶段-{number:03d}.md'
        stage_target = self.home / stage_rel
        assignment = s.get('stage_assignment')
        replacement = assignment and assignment['replaces_batch']
        if replacement:
            require(s['publications'][-1]['batch_id'] == replacement and
                    s['publications'][-1]['phase_number'] == number and stage_target.is_file(),
                    'Same-stage replacement baseline mismatch', 3)
        else:
            require(not stage_target.exists(), 'Phase target already exists', 3)
        if s.get('publication_plan'):
            stage = (self.home / s['publication_plan']['outputs']['stage']['path']).read_bytes()
            handover = (self.home / s['publication_plan']['outputs']['handover']['path']).read_bytes()
        else:
            # Legacy plain-text storage tests remain supported; linked documents need a reviewed plan.
            stage = (base / 'stage.md').read_bytes()
            handover = (base / 'handover.md').read_bytes()
            require(not any(re.search(rb'\]\(|(?m:^ {0,3}\[[^\]]+\]:)|\b(?:href|src)\s*=', data)
                            for data in (stage, handover)), 'Linked documents require prepare-publication before review/approval', 3)
        publication = {'batch_id': batch, 'phase_number': number, 'content_hash': snap['content_hash'],
                       'anchor': s['coverage']['end'], 'formal_hashes': {
                           stage_rel: digest(stage), '接手单元.md': digest(handover)}}
        if assignment:
            publication.update(stage_key=assignment['stage_key'], stage_start=s['coverage']['start'],
                               previous_compaction=s['coverage']['previous_compaction'],
                               replaces_batch=replacement, observed_compaction=assignment['observed_compaction'])
        final = json.loads(json.dumps(s))
        final.update(status='published', phase_number=number, published_anchor=s['coverage']['end'],
                     updated_at=now(), revision=s['revision'] + 1)
        final['publications'].append(publication)
        lines = ['# 对话目录', '', f'聊天ID：{self.thread}', '', '[当前接手](接手单元.md)', '']
        for n in sorted({p['phase_number'] for p in final['publications']}):
            lines.append(f'- [阶段{n:03d}](阶段单元/阶段-{n:03d}.md)')
        chat_index = ('\n'.join(lines) + '\n').encode('utf-8')
        publication['formal_hashes']['对话目录.md'] = digest(chat_index)
        project_lines = ['# 项目目录', '']
        threads = {self.thread}
        for p in self.root.iterdir():
            if p.name.startswith('.') or not p.is_dir() or p.name == self.thread:
                continue
            path = self.safe(p / '.状态/state.json')
            if path.exists() and read_json(path).get('publications'):
                threads.add(p.name)
        for thread in sorted(threads):
            project_lines.append(f'- [{thread}]({thread}/对话目录.md)')
        project_index = ('\n'.join(project_lines) + '\n').encode('utf-8')
        targets = [(stage_target, stage), (self.home / '接手单元.md', handover),
                   (self.home / '对话目录.md', chat_index),
                   (self.root / '项目目录.md', project_index),
                   (self.project_baseline, encode({'schema_version': '0.1', 'index_sha256': digest(project_index),
                                                  'thread_id': self.thread, 'batch_id': batch})),
                   (self.state_path, encode(final))]
        operations = []
        for index, (target, data) in enumerate(targets):
            snapshot = base / '.发布快照' / str(index)
            backup = self.home / '.恢复备份' / batch / str(index)
            before = self.file_hash(target)
            if before is not None:
                self.write(backup, target.read_bytes())
            self.write(snapshot, data)
            operations.append({'target': target.relative_to(self.root).as_posix(),
                'before': before, 'after': digest(data), 'snapshot': snapshot.relative_to(self.root).as_posix(),
                'backup': backup.relative_to(self.root).as_posix() if before is not None else None})
        journal = {'schema_version': '0.2', 'thread_id': self.thread, 'batch_id': batch,
                   'transaction_id': uuid.uuid4().hex,
                   'status': 'pending', 'created_at': now(), 'operations': operations}
        self.write(self.journal_path, encode(journal))
        return self.apply_journal(journal, 'complete')

    @staticmethod
    def inheritance_range(value):
        span = catalog.obj(value, 'read range')
        kind = span.get('kind')
        if kind == 'full':
            require(set(span) == {'kind'}, 'Invalid full range')
        else:
            require(kind in ('lines', 'pages', 'frames') and set(span) == {'kind', 'start', 'end'},
                    'Read range must have explicit coordinates')
            start = catalog.integer(span['start'], 'range start', 1)
            require(catalog.integer(span['end'], 'range end', 1) >= start, 'Inverted read range')
        return span

    def check_inheritance_delivery(self, receipt, instruction):
        for name in ('receipt_id', 'preflight_id', 'delivered_at', 'origin_agent'):
            catalog.string(receipt.get(name), name)
        for name in ('selection_hash', 'source_sha256', 'delivered_hash'):
            catalog.match(receipt.get(name), catalog.SHA, name)
        actual = self.inheritance_range(receipt.get('actual_range'))
        mode = receipt.get('read_mode')
        require(mode in ('direct_text', 'direct_image', 'delegate_summary', 'page_images', 'sampled_frames'),
                'Expected an actual content delivery')
        adapter = receipt.get('read_option')
        require(adapter is not None or mode not in ('page_images', 'sampled_frames'), 'Missing tool read option')
        require((actual['kind'] in ('full', 'lines') or adapter is not None)
                and (mode != 'direct_image' or actual['kind'] == 'full'),
                'This delivery mode and range need a verified extraction adapter', 3)
        reference = Path(catalog.absolute(receipt.get('delivery_ref'), 'delivery_ref'))
        require(reference.is_file(), 'Delivery evidence file missing', 3)
        evidence_data = reference.read_bytes()
        delivery = json.loads(evidence_data.decode('utf-8-sig'))
        catalog.obj(delivery, 'delivery evidence')
        require(delivery.get('schema_version') == 'delivery-1' and
                encode(delivery.get('receipt')) == encode({k: v for k, v in receipt.items() if k != 'delivery_ref'}) and
                delivery.get('receiver_thread') == self.thread and
                catalog.path_key(delivery.get('receiver_project')) == catalog.path_key(str(self.project)) and
                delivery.get('instruction_ref') == instruction['message_ref'],
                'Delivery evidence identity or authorization mismatch', 3)
        approved = self.inheritance_range(delivery.get('approved_range'))
        require(approved['kind'] == 'full' or (actual['kind'] == approved['kind'] and
                approved['start'] <= actual['start'] <= actual['end'] <= approved['end']),
                'Actual delivery exceeds authorized range', 3)
        source_key = catalog.string(receipt.get('source_chat_key'), 'source key')
        project_id, _, thread = source_key.partition(':')
        historical = bool(re.fullmatch(r'legacy-[a-f0-9]{40}', thread))
        source_thread = ('00000000-0000-4000-8000-000000000000' if historical
                         else catalog.check_key(source_key).partition(':')[2])
        source = Store(catalog.absolute(receipt.get('source_project_root'), 'source project'), source_thread)
        require(not source.pending(), 'Source project has an incomplete transaction', 3)
        source_catalog, source_baseline = source.catalog_baseline()
        require(source_catalog and source_catalog['project_id'] == project_id, 'Source project identity mismatch', 3)
        entry = next((c for c in source_catalog['chats'] if c['thread_id'] == thread), None)
        require(entry is not None or historical, 'Receipt source chat is not registered', 3)
        unit_id, material_version = receipt.get('source_unit_id'), receipt.get('material_version')
        require((unit_id is None) != (material_version is None), 'Specify one source unit or material version')
        frozen_source = None
        if unit_id is not None:
            require(mode != 'direct_image', 'Direct images require a registered image material', 3)
            catalog.match(unit_id, catalog.TOKEN, 'source unit ID')
            units = entry['distill_units'] + ([entry['handover']] if entry['handover'] else []) if entry else []
            unit = next((u for u in units if u['unit_id'] == unit_id), None)
            if unit is None:
                legacy = next((row for row in source_catalog.get('legacy_units', [])
                               if row['unit_id'] == unit_id and
                               (row['thread_id'] == thread or historical and row['thread_id'] is None
                                and unit_id == thread)), None)
                if legacy is not None:
                    expected_path = source.safe(source.root / legacy['path'])
                    expected_hash = legacy['sha256']
                    if entry and legacy['original_role'] == 'handover':
                        original = source.home / '接手单元.md'
                        if catalog.path_key(receipt['source_path']) == catalog.path_key(str(original)):
                            expected_path, frozen_source = original, expected_path
                else:
                    require(not historical, 'Unknown legacy history source')
                    expected_path, expected_hash, frozen_source = self.historical_handover(source, unit_id)
            else:
                expected_path = source.safe(source.root / unit['path'])
                expected_hash = unit['sha256']
        else:
            require(entry is not None, 'Historical unit source cannot supply a material version')
            version = catalog.obj(material_version, 'material version')
            associated = {u['unit_id'] for u in entry['distill_units'] + ([entry['handover']] if entry['handover'] else [])}
            material = next((m for m in source_catalog['materials']
                             if (m['material_id'] in entry['material_ids'] or associated.intersection(m['unit_ids'])) and
                             (m['material_id'], m['version_id']) == (version.get('material_id'), version.get('version_id'))), None)
            require(material is not None, 'Unknown source material version', 3)
            expected_path = (source.safe(source.root / material['saved_path']) if material['saved_path'] else
                             Path(material['source_path']))
            if mode == 'direct_image':
                require(catalog.is_supported_image(expected_path, material['media_type']),
                        'Direct image delivery requires a registered PNG or JPEG', 3)
            expected_hash = material['sha256']
        source_path = Path(catalog.absolute(receipt.get('source_path'), 'source path'))
        require(catalog.path_key(str(expected_path)) == catalog.path_key(str(source_path)) and
                expected_hash == receipt['source_sha256'], 'Source version or path mismatch', 3)
        source_path = frozen_source or source_path
        require(source_path.is_file(), 'Delivery source missing', 3)
        if adapter is not None:
            from readers import extract_text, inspect_subtitle, inspect_pdf, inspect_media, normalize_range
            require(normalize_range(adapter['range']) == actual and file_digest(source_path) == expected_hash,
                    'Delivery source or scope changed', 3)
            require(receipt.get('tool_ref') and receipt.get('confirmed_complete') is True,
                    'Missing actual tool confirmation', 3)
            if mode == 'direct_text':
                require(adapter['mode'] in ('text', 'transcript'), 'Invalid text adapter')
                extracted = (inspect_subtitle(source_path, adapter['subtitle_stream'], include_text=True)
                             if adapter['mode'] == 'transcript' else extract_text(source_path, adapter))
                require(extracted.get('status') == 'ok' and extracted['source_sha256'] == expected_hash
                        and extracted['actual_range'] == actual and digest(extracted['text'].encode()) == receipt['delivered_hash'],
                        'Delivered text hash does not match actual range', 3)
            elif mode == 'page_images':
                pdf = inspect_pdf(source_path)
                require(adapter['mode'] == mode and actual['kind'] == 'pages' and pdf.get('status') == 'ok'
                        and actual['end'] <= pdf['page_count'], 'Invalid page image scope', 3)
            elif mode == 'sampled_frames':
                media = inspect_media(source_path)
                step = adapter.get('sample_step_seconds')
                require(adapter['mode'] == mode and actual['kind'] == 'frames' and media.get('kind') == 'video'
                        and type(step) in (int, float) and 0 < step <= media['duration_seconds']
                        and (actual['end'] - 1) * step < media['duration_seconds'], 'Invalid frame scope', 3)
            elif mode == 'delegate_summary':
                require(adapter['mode'] == mode and actual['kind'] != 'frames', 'Invalid delegated scope')
                if actual['kind'] != 'full':
                    require(extract_text(source_path, dict(adapter, mode='text'))['status'] == 'ok',
                            'Delegated range exceeds source', 3)
            else:
                require(adapter['mode'] == 'image', 'Invalid image adapter')
        elif mode == 'direct_text' or actual['kind'] == 'lines':
            data = source_path.read_bytes()
            require(digest(data) == expected_hash, 'Source bytes changed after delivery', 3)
            text = data.decode('utf-8')
            if actual['kind'] == 'lines':
                lines = text.splitlines(keepends=True)
                require(actual['end'] <= len(lines), 'Actual range exceeds source', 3)
                data = ''.join(lines[actual['start'] - 1:actual['end']]).encode('utf-8')
            if mode == 'direct_text':
                require(digest(data) == receipt['delivered_hash'], 'Delivered text hash does not match actual range', 3)
        else:
            require(file_digest(source_path) == expected_hash, 'Source bytes changed after delivery', 3)
        if mode != 'direct_text':
            payload = Path(catalog.absolute(delivery.get('payload_path'), 'delivered payload'))
            require(payload.is_file() and file_digest(payload) == receipt['delivered_hash'],
                    'Delivered payload missing or changed', 3)
            if mode == 'direct_image':
                require(receipt['delivered_hash'] == expected_hash, 'Delivered image differs from the bound source', 3)
            elif mode == 'delegate_summary':
                delegated = catalog.obj(receipt.get('delegation'), 'delegated summary provenance')
                for field in ('agent_id', 'summary_path', 'limitations'):
                    catalog.string(delegated.get(field), field)
                require(catalog.path_key(delegated['summary_path']) == catalog.path_key(str(payload)) and
                        self.inheritance_range(delegated.get('source_range')) == actual,
                        'Delegated summary payload or source range mismatch', 3)
        require(source.catalog_baseline()[1] == source_baseline and not source.pending(),
                'Source catalog changed during verification', 3)
        return source.project, project_id, digest(evidence_data)

    def historical_handover(self, source, unit_id):
        state = source.load()
        publications = state['publications'] if state else []
        publication = next((p for p in publications if 'handover-' + p['batch_id'] == unit_id), None)
        require(publication is not None and publication.get('unit_model') == 'incremental_v1',
                'Unknown source unit version', 3)
        journal = source.read_fusion_journal('distill', publication['batch_id'])
        require(journal['status'] == 'committed', 'Historical handover publication is incomplete', 3)
        source.verify_fusion_terminal(journal)
        operation = journal['operations'][1]
        return (source.safe(source.root / operation['target']), operation['after'],
                source.safe(source.root / operation['snapshot']))

    @staticmethod
    def check_event_retry(event, event_id, receipt, instruction, reserved):
        require(event.get('event_id') == event_id and
                encode({k: v for k, v in event.items() if k not in reserved}) == encode(receipt) and
                encode(event['instruction']) == encode(instruction),
                'Event ID conflicts with an earlier delivery', 3)

    def prior_inheritance_delivery(self, event_id, receipt, instruction, reserved):
        directory = self.safe(self.home / '.继承/transactions')
        for path in sorted(directory.glob('*/journal.json')):
            journal = self.read_fusion_journal('inherit', path.parent.name)
            if journal['event_id'] != event_id or journal['status'] != 'rolled_back':
                continue
            self.verify_fusion_terminal(journal)
            operation = journal['operations'][0]
            snapshot = self.safe(self.root / operation['snapshot'])
            require(self.file_hash(snapshot) == operation['after'], 'Prior verified event snapshot missing/changed', 3)
            event = read_json(snapshot)
            self.check_event_retry(event, event_id, receipt, instruction, reserved)
            project_root = Path(catalog.absolute(event['registered_source_root'], 'registered source root'))
            return project_root, event['source_chat_key'].partition(':')[0], event['delivery_evidence_sha256']
        return None

    def commit_inheritance(self, receipt, event_id, instruction):
        try:
            return self._commit_inheritance(receipt, event_id, instruction)
        except (ValueError, KeyError, TypeError) as exc:
            raise StoreError('Invalid inheritance evidence: ' + str(exc), 2) from exc

    def _commit_inheritance(self, receipt, event_id, instruction):
        catalog.obj(receipt, 'receipt')
        catalog.obj(instruction, 'instruction')
        for field in ('message_ref', 'user_text'):
            catalog.string(instruction.get(field), field)
        catalog.match(event_id, catalog.TOKEN, 'event ID')
        reserved = {'event_id', 'receiver_chat_key', 'recorded_at', 'instruction_ref', 'instruction',
                    'delivery_evidence_sha256', 'transaction_ref', 'schema_version', 'registered_source_root'}
        require(not reserved.intersection(receipt), 'Receipt cannot supply event fields')
        with self.locked():
            require(not self.pending(), 'Pending project transaction must be recovered first', 3)
            self.require_inheritance_unpaused()
            value, current = self.catalog_baseline()
            event_path = self.event_path(event_id)
            if event_path.exists():
                event = read_json(event_path)
                self.check_event_retry(event, event_id, receipt, instruction, reserved)
                journal = self.read_fusion_journal('inherit', event['transaction_ref'])
                require(journal['status'] == 'committed' and journal['event_id'] == event_id,
                        'Existing event lacks a committed transaction', 3)
                self.verify_fusion_terminal(journal)
                edge = next((e for e in value['edges'] if event_id in e['event_refs'] and
                             e['receiver_chat_key'] == event['receiver_chat_key']), None)
                require(edge and edge['source_chat_key'] == event['source_chat_key'],
                        'Event missing from current relationship history', 3)
                return {'status': 'recorded', 'event': event, 'edge': edge, 'already_recorded': True}
            if value is None:
                value = self.new_catalog()
            source_root, source_id, evidence_hash = (
                self.prior_inheritance_delivery(event_id, receipt, instruction, reserved)
                or self.check_inheritance_delivery(receipt, instruction))
            updated = now()
            existed = any(c['thread_id'] == self.thread for c in value['chats'])
            if not existed:
                require(self.file_hash(self.home / '对话目录.md') is None and
                        self.file_hash(self.home / '接手单元.md') is None,
                        'Receiver has untracked formal files', 3)
            chat = self.chat_entry(value, updated)
            same_project = catalog.path_key(str(source_root)) == catalog.path_key(str(self.project))
            require(same_project == (source_id == value['project_id']), 'Project identity conflicts with known root', 3)
            if not same_project:
                known = next((p for p in value['known_projects'] if p['project_id'] == source_id), None)
                if known:
                    require(catalog.path_key(known['root']) == catalog.path_key(str(source_root)),
                            'Source project root changed', 3)
                else:
                    value['known_projects'].append({'project_id': source_id, 'root': str(source_root),
                        'catalog_path': str(source_root / '上下文维护/.状态/catalog.json'),
                        'source_ref': receipt['delivery_ref']})
            source_key, receiver = receipt['source_chat_key'], chat['chat_key']
            edge = next((e for e in value['edges'] if
                         (e['source_chat_key'], e['receiver_chat_key']) == (source_key, receiver)), None)
            if edge is None:
                edge = {'source_chat_key': source_key, 'receiver_chat_key': receiver, 'event_refs': []}
                value['edges'].append(edge)
            require(not any(event_id in e['event_refs'] for e in value['edges'] if
                            e['receiver_chat_key'] == receiver), 'Event is indexed but its file is missing', 3)
            edge['event_refs'].append(event_id)
            chat['pending_since_publication'].append(event_id)
            value['revision'] += 1
            ref = 'i-' + uuid.uuid4().hex
            event = dict(receipt, schema_version='read-event-1', event_id=event_id, receiver_chat_key=receiver,
                         instruction_ref=instruction['message_ref'], instruction=instruction, recorded_at=updated,
                         transaction_ref=ref, delivery_evidence_sha256=evidence_hash,
                         registered_source_root=str(source_root))
            outputs = catalog.render_directories(value, receiver)
            outputs['.状态/catalog.json'] = encode(value)
            prior, before = self.fusion_directory_before(current)
            event_target = event_path.relative_to(self.root).as_posix()
            before[event_target] = None
            baseline = self.planned_baseline(value, outputs, 'inherit', ref, prior)
            targets = [(event_target, encode(event)), *outputs.items(), ('.状态/project-baseline.json', baseline)]
            self.start_fusion_transaction('inherit', ref, targets, before, event_id=event_id,
                                          source_chat_key=source_key, receiver_chat_key=receiver)
            return {'status': 'recorded', 'event': event, 'edge': edge, 'transaction_ref': ref}

    def require_inheritance_unpaused(self):
        require(not self.pending_compactions(), 'Compaction pending; resolve before inheritance write', 3)
        if self.safe(self.interruption_path).exists():
            require(read_json(self.interruption_path).get('status') != 'awaiting_user',
                    'Compaction interrupted work; wait for explicit user instruction', 3)

    def recover_inheritance(self, transaction_id, mode):
        with self.locked():
            self.require_inheritance_unpaused()
            return self.fusion_recover('inherit', transaction_id, mode)

    def fusion_location(self, kind, ref):
        if kind == 'distill':
            base = self.batch_dir(ref) / '.发布快照'
        else:
            require(kind == 'inherit' and isinstance(ref, str) and re.fullmatch(r'i-[0-9a-f]{32}', ref),
                    'Invalid inheritance transaction ID')
            base = self.home / '.继承/transactions' / ref
        return self.safe(base)

    def read_fusion_journal(self, kind, ref):
        path = self.fusion_location(kind, ref) / 'journal.json'
        require(self.safe(path).is_file(), f'Missing {kind} transaction {ref}', 3)
        journal = read_json(path)
        self.validate_fusion_journal(journal)
        require(journal['kind'] == kind and journal['transaction_ref'] == ref,
                'Transaction location does not match identity', 3)
        marker = self.safe(path.with_name('started.json'))
        if marker.exists():
            require(read_json(marker) == self.fusion_start_identity(journal),
                    'Transaction start marker does not match identity', 3)
        else:
            require(journal['status'] == 'pending', 'Missing terminal transaction start marker', 3)
        return journal

    def fusion_start_identity(self, journal):
        return {key: journal[key] for key in ('schema_version', 'thread_id', 'project_root', 'kind', 'transaction_ref')}

    def ensure_fusion_start(self, journal):
        marker = self.safe(self.fusion_location(journal['kind'], journal['transaction_ref']) / 'started.json')
        identity = self.fusion_start_identity(journal)
        if marker.exists():
            require(read_json(marker) == identity, 'Transaction start marker does not match identity', 3)
            return
        require(all(self.file_hash(self.root / op['target']) == op['before'] for op in journal['operations']),
                'Missing transaction start marker after a target changed', 3)
        self.write(marker, encode(identity))

    def fusion_targets(self, journal):
        chat, project, cat = f'{self.thread}/对话目录.md', '项目目录.md', '.状态/catalog.json'
        baseline = '.状态/project-baseline.json'
        if journal['kind'] == 'distill':
            number = catalog.integer(journal.get('number'), 'distillation number', 1)
            return [f'{self.thread}/蒸馏单元/蒸馏-{number:03d}.md', f'{self.thread}/接手单元.md',
                    chat, project, cat, baseline, f'{self.thread}/.状态/state.json']
        event_id = catalog.match(journal.get('event_id'), catalog.TOKEN, 'event ID')
        event = f'{self.thread}/.继承/events/{catalog.event_filename(event_id)}'
        return [event, chat, project, cat, baseline]

    def validate_fusion_journal(self, journal):
        try:
            kind = journal['kind']
            ref = journal['transaction_ref']
            base = self.fusion_location(kind, ref).relative_to(self.root).as_posix()
            require(journal.get('schema_version') == '0.3' and journal['thread_id'] == self.thread and
                    catalog.path_key(journal['project_root']) == catalog.path_key(str(self.project)) and
                    journal.get('status') in ('pending', 'committed', 'rolled_back'),
                    'Invalid fusion transaction schema/identity/status', 3)
            catalog.match(journal.get('transaction_id'), r'[a-f0-9]{32}', 'transaction identity')
            catalog.string(journal.get('created_at'), 'transaction creation time')
            ops = catalog.array(journal.get('operations'), 'operations')
            require([catalog.obj(o, 'operation').get('target') for o in ops] == self.fusion_targets(journal),
                    'Invalid fusion transaction target layout', 3)
            for i, op in enumerate(ops):
                catalog.match(op['after'], catalog.SHA, 'after hash')
                if op['before'] is not None:
                    catalog.match(op['before'], catalog.SHA, 'before hash')
                require(op['snapshot'] == f'{base}/{journal["transaction_id"]}/after/{i}' and
                        op['backup'] == (None if op['before'] is None else
                                         f'{base}/{journal["transaction_id"]}/before/{i}'),
                        'Invalid fusion transaction snapshot layout', 3)
            require(ops[0]['before'] is None, 'Immutable target cannot be overwritten', 3)
        except (KeyError, ValueError, TypeError) as exc:
            raise StoreError('Malformed fusion transaction: ' + str(exc), 3) from exc

    def fusion_identity(self, journal):
        return digest(encode({k: v for k, v in journal.items() if k not in ('status', 'finished_at')}))

    def fusion_receipt_path(self, journal):
        base = self.fusion_location(journal['kind'], journal['transaction_ref'])
        return self.safe(base / journal['transaction_id'] / 'receipt.json')

    def check_fusion_receipt(self, journal, outcome):
        receipt_path = self.fusion_receipt_path(journal)
        require(receipt_path.is_file(), 'Missing fusion completion receipt', 3)
        receipt = read_json(receipt_path)
        require(receipt.get('journal_sha256') == self.fusion_identity(journal) and
                receipt.get('outcome') == outcome and
                receipt.get('effects') == {o['target']: o['after' if outcome == 'committed' else 'before']
                                           for o in journal['operations']},
                'Fusion completion receipt disagrees with transaction', 3)

    def verify_fusion_terminal(self, journal):
        self.check_fusion_receipt(journal, journal['status'])
        operation = journal['operations'][0]
        committed = journal['status'] == 'committed'
        if committed:
            require(self.file_hash(self.root / operation['target']) == operation['after'],
                    'Committed immutable target missing or changed', 3)
        elif journal['kind'] == 'inherit':
            self.verify_rolled_back_event(journal, operation)
        if journal['kind'] == 'inherit' and committed:
            event = read_json(self.safe(self.root / operation['target']))
            require(all(event.get(k) == journal.get(k) for k in ('event_id', 'source_chat_key',
                                                                 'receiver_chat_key', 'transaction_ref')),
                    'Committed event does not match transaction identity', 3)
        if journal['kind'] == 'distill':
            state = self.load()
            publications = [] if state is None else state['publications']
            publication = next((p for p in publications if p['batch_id'] == journal['transaction_ref']), None)
            require((publication is not None) == committed, 'Transaction contradicts publication state', 3)
            if committed:
                require(publication['content_hash'] == journal.get('content_hash') and
                        publication['number'] == journal['number'] and
                        publication['anchor'] == journal.get('anchor') and
                        publication['formal_hashes'] == {o['target'].split('/', 1)[1]: o['after']
                                                        for o in journal['operations'][:3]},
                        'Publication effect disagrees with transaction', 3)
                if publication == publications[-1]:
                    require(state['published_anchor'] == publication['anchor'] and
                            state['distill_number'] == journal['number'], 'Committed anchor changed', 3)
            else:
                self.verify_rolled_back_distillation(journal, operation, state, publications)

    def verify_rolled_back_distillation(self, journal, operation, state, publications):
        current_hash = self.file_hash(self.root / operation['target'])
        if current_hash is None:
            return
        owner = next((p['batch_id'] for p in publications if p.get('number') == journal['number']), None)
        ref = owner or (state and state['batch_id'])
        message = 'Rolled-back distillation target reappeared without an owning publication'
        require(ref and ref != journal['transaction_ref'] and
                self.safe(self.fusion_location('distill', ref) / 'journal.json').is_file(), message, 3)
        later = self.read_fusion_journal('distill', ref)
        binding = later['operations'][0]
        require(binding['target'] == operation['target'] and binding['after'] == current_hash and
                (later['status'] == 'pending' or owner and later['status'] == 'committed'), message, 3)
        if later['status'] == 'committed':
            self.verify_fusion_terminal(later)

    def verify_rolled_back_event(self, journal, operation):
        target = self.safe(self.root / operation['target'])
        current_hash = self.file_hash(target)
        if current_hash is None:
            return
        event = read_json(target)
        ref = event.get('transaction_ref')
        require(ref != journal['transaction_ref'], 'Rolled-back event target reappeared', 3)
        later = self.read_fusion_journal('inherit', ref)
        binding = later['operations'][0]
        require(binding['target'] == operation['target'] and binding['after'] == current_hash and
                later['event_id'] == journal['event_id'] and later['status'] in ('pending', 'committed'),
                'Rolled-back event target has no later owning transaction', 3)
        if later['status'] == 'committed':
            self.check_fusion_receipt(later, 'committed')

    def start_fusion_transaction(self, kind, ref, targets, expected_before, **identity):
        base = self.fusion_location(kind, ref)
        path = base / 'journal.json'
        if self.safe(path).exists():
            existing = self.read_fusion_journal(kind, ref)
            self.verify_fusion_terminal(existing)
            require(existing['status'] == 'rolled_back', 'Transaction already exists', 3)
        transaction_id = uuid.uuid4().hex
        journal = {'schema_version': '0.3', 'kind': kind, 'project_root': str(self.project),
                   'thread_id': self.thread, 'transaction_ref': ref, 'transaction_id': transaction_id,
                   'created_at': now(), 'status': 'pending', 'operations': [], **identity}
        for i, (target, data) in enumerate(targets):
            before = expected_before[target]
            require(self.file_hash(self.root / target) == before, 'Transaction target changed since verification', 3)
            folder = base / transaction_id
            snapshot = folder / 'after' / str(i)
            backup = folder / 'before' / str(i)
            if before is not None:
                previous = self.safe(self.root / target).read_bytes()
                require(digest(previous) == before, 'Transaction target changed during preparation', 3)
                self.write(backup, previous)
            self.write(snapshot, data)
            journal['operations'].append({'target': target, 'before': before, 'after': digest(data),
                'snapshot': snapshot.relative_to(self.root).as_posix(),
                'backup': backup.relative_to(self.root).as_posix() if before is not None else None})
        self.validate_fusion_journal(journal)
        require(all(self.file_hash(self.root / op['target']) == op['before'] for op in journal['operations']),
                'Transaction target changed during backup preparation', 3)
        self.write(path, encode(journal))
        return self.apply_fusion_transaction(journal, 'complete')

    def apply_fusion_transaction(self, journal, mode):
        require(mode in ('complete', 'rollback'), 'Unknown recovery mode')
        self.validate_fusion_journal(journal)
        outcome = 'committed' if mode == 'complete' else 'rolled_back'
        receipt = self.fusion_receipt_path(journal)
        if receipt.exists():
            self.check_fusion_receipt(journal, outcome)
        for op in journal['operations']:
            self.fusion_target_observation(op)
            require(self.file_hash(self.root / op['snapshot']) == op['after'] and
                    (op['backup'] is None or self.file_hash(self.root / op['backup']) == op['before']),
                    'Recovery snapshot or backup changed', 3)
        ops = journal['operations']
        self.check_fusion_snapshot_effect(journal)
        self.check_fusion_project_dependencies(journal)
        self.ensure_fusion_start(journal)
        for op in ops:
            self.fusion_target_observation(op)
        field = 'after' if mode == 'complete' else 'before'
        for op in ops if mode == 'complete' else reversed(ops):
            target = self.safe(self.root / op['target'])
            expected = op[field]
            current = self.fusion_target_observation(op)
            if current == expected:
                continue
            if expected is None:
                self.displace_fusion_target(target, current, op)
            else:
                source = self.safe(self.root / op['snapshot' if mode == 'complete' else 'backup'])
                require(digest(data := source.read_bytes()) == expected, 'Recovery bytes changed', 3)
                self._fusion_write_guard = (target, current, op)
                try:
                    self.write(target, data)
                finally:
                    self._fusion_write_guard = None
        require(all(self.file_hash(self.root / o['target']) == o[field] for o in ops),
                'Transaction targets differ from requested terminal outcome', 3)
        self.check_fusion_project_dependencies(journal)
        if not receipt.exists():
            self.write(receipt, encode({'journal_sha256': self.fusion_identity(journal), 'outcome': outcome,
                                        'effects': {o['target']: o[field] for o in ops}, 'finished_at': now()}))
        terminal = dict(journal, status=outcome, finished_at=now())
        self.verify_fusion_terminal(terminal)
        self.write(self.fusion_location(journal['kind'], journal['transaction_ref']) / 'journal.json', encode(terminal))
        return {'status': outcome, 'kind': journal['kind'], 'transaction_ref': journal['transaction_ref'],
                'recovery': mode}

    def fusion_displacement_dir(self, op):
        snapshot = self.safe(self.root / op['snapshot'])
        return self.safe(snapshot.parent.parent / 'displaced' / snapshot.name)

    def fusion_target_observation(self, op):
        target = self.safe(self.root / op['target'])
        current = self.file_hash(target)
        allowed = (op['before'], op['after'])
        displaced = self.fusion_displacement_dir(op)
        copies = list(displaced.glob('*.bin'))
        require(all(self.file_hash(path) in allowed for path in copies),
                'Recovery target changed externally; review preserved bytes in ' + str(displaced), 3)
        require(current in allowed or current is None and copies,
                'Recovery target changed externally; preserve transaction for reconciliation', 3)
        return current

    @staticmethod
    def install_without_replacing(source, target):
        if os.name == 'nt':
            os.rename(source, target)
        else:
            os.link(source, target)

    def displace_fusion_target(self, target, observed, op):
        directory = self.fusion_displacement_dir(op)
        self.mkdir(directory)
        displaced = self.safe(directory / (uuid.uuid4().hex + '.bin'))
        os.rename(target, displaced)
        if self.file_hash(displaced) != observed:
            # Keep the displaced bytes. Restore their original name only if another
            # editor has not installed a new file there in the meantime.
            copy = self.safe(directory / (uuid.uuid4().hex + '.restore'))
            try:
                self.write(copy, displaced.read_bytes())
                self.install_without_replacing(copy, target)
            except OSError:
                pass
            finally:
                if copy.exists():
                    copy.unlink()
            raise StoreError('Recovery target changed externally; preserved at ' + str(displaced), 3)

    def replace_fusion_target(self, target, temp, observed, op):
        require(self.file_hash(target) == observed, 'Recovery target changed externally before replacement', 3)
        if observed is not None:
            self.displace_fusion_target(target, observed, op)
        try:
            self.install_without_replacing(temp, target)
        except FileExistsError as exc:
            raise StoreError('Recovery target changed externally before installation', 3) from exc

    def check_fusion_project_dependencies(self, journal):
        """Check formal files carried forward without an operation in this journal."""
        ops = journal['operations']
        modified = {op['target'] for op in ops}
        catalog_op = ops[4 if journal['kind'] == 'distill' else 3]
        baseline_op = ops[5 if journal['kind'] == 'distill' else 4]

        def snapshot(op):
            data = self.safe(self.root / op['snapshot']).read_bytes()
            require(digest(data) == op['after'], 'Recovery dependency snapshot changed', 3)
            return json.loads(data)

        value = snapshot(catalog_op)
        baseline = snapshot(baseline_op)
        expected = dict(baseline['chat_indexes'])
        for chat in value['chats']:
            handover = chat['handover']
            expected[f'{chat["thread_id"]}/接手单元.md'] = handover['sha256'] if handover else None
            expected.update((unit['path'], unit['sha256']) for unit in chat['distill_units'])
        for path, sha in expected.items():
            if path not in modified:
                require(self.file_hash(self.root / path) == sha, 'Project dependency changed: ' + path, 3)
        for edge in value['edges']:
            project_id, _, thread = edge['receiver_chat_key'].partition(':')
            if project_id != value['project_id']:
                continue
            owner = self if thread == self.thread else Store(str(self.project), thread)
            for event_id in edge['event_refs']:
                path = owner.event_path(event_id).relative_to(self.root).as_posix()
                if path not in modified:
                    owner.verify_indexed_event(event_id, edge)

    def check_fusion_snapshot_effect(self, journal):
        ops = journal['operations']
        distill = journal['kind'] == 'distill'
        pos = 2 if distill else 1
        try:
            value = catalog.validate_catalog(read_json(self.safe(self.root / ops[pos + 2]['snapshot'])))
            baseline = read_json(self.safe(self.root / ops[pos + 3]['snapshot']))
            key = catalog.chat_key(value['project_id'], self.thread)
            indexed = next(c for c in value['chats'] if c['chat_key'] == key)
            require(catalog.path_key(value['project_root']) == catalog.path_key(str(self.project)) and
                    baseline['schema_version'] == value['schema_version'] and baseline['revision'] == value['revision'] and
                    baseline['catalog_sha256'] == ops[pos + 2]['after'] and
                    baseline['project_index_sha256'] == ops[pos + 1]['after'] and
                    baseline['chat_indexes'][indexed['directory_path']] == ops[pos]['after'] and
                    all(baseline[k] == journal[k] for k in ('kind', 'transaction_ref', 'thread_id')),
                    'Transaction snapshot baseline contradicts its effects', 3)
            if distill:
                draft = read_json(self.safe(self.root / ops[-1]['backup']))
                final = read_json(self.safe(self.root / ops[-1]['snapshot']))
                snap = self.verify_candidate(draft)
                require(snap['content_hash'] == journal['content_hash'] and draft['approval'],
                        'Transaction snapshot lacks the bound approved content', 3)
                baseline_op = ops[pos + 3]
                reviewed_baseline = None
                if baseline_op['before'] is not None:
                    old = read_json(self.safe(self.root / baseline_op['backup']))
                    reviewed_baseline = {'sha256': baseline_op['before'], 'revision': old['revision']}
                require(snap['publication_plan']['baseline'] == reviewed_baseline,
                        'Transaction snapshots differ from the reviewed baseline', 3)
                self.passing_reviews(draft, check_current_baseline=False)
                approval = self.check_record(draft['approval'])
                self.evidence(draft, approval, 'approval', check_current_baseline=False)
                require([(a['target'], a['sha256']) for a in snap['publication_plan']['artifacts'] if a['target']] ==
                        [(o['target'], o['after']) for o in ops[:5]],
                        'Transaction snapshot differs from approved artifacts', 3)
                require(final['publications'][:-1] == draft['publications'] and final['status'] == 'published' and
                        final['published_anchor'] == journal['anchor'] and
                        final['distill_number'] == journal['number'] and
                        len(indexed['distill_units']) == journal['number'] and
                        indexed['distill_units'][-1]['sha256'] == ops[0]['after'] and
                        indexed['handover']['sha256'] == ops[1]['after'], 'Wrong distillation snapshot effect', 3)
            else:
                event = read_json(self.safe(self.root / ops[0]['snapshot']))
                require(key == event.get('receiver_chat_key') and
                        all(event.get(k) == journal.get(k) for k in ('event_id', 'source_chat_key',
                                                                     'receiver_chat_key', 'transaction_ref')) and
                        journal['event_id'] in indexed['pending_since_publication'] and
                        any(e['source_chat_key'] == journal['source_chat_key'] and e['receiver_chat_key'] == key and
                            journal['event_id'] in e['event_refs'] for e in value['edges']),
                        'Inheritance snapshot does not record the bound event and edge', 3)
        except (KeyError, TypeError, ValueError, StopIteration) as exc:
            raise StoreError('Malformed transaction snapshot effect: ' + str(exc), 3) from exc

    def fusion_recover(self, kind, ref, mode):
        require(mode in ('complete', 'rollback'), 'Unknown recovery mode')
        journal = self.read_fusion_journal(kind, ref)
        if journal['status'] == 'pending':
            return self.apply_fusion_transaction(journal, mode)
        self.verify_fusion_terminal(journal)
        require(journal['status'] == ('committed' if mode == 'complete' else 'rolled_back'),
                'Transaction already finished in another direction', 3)
        require(not self.pending(), 'Resolve incomplete project transactions before verifying a terminal outcome', 3)
        value, _ = self.catalog_baseline()
        registered = value and any(chat['thread_id'] == self.thread for chat in value['chats'])
        if journal['status'] == 'committed':
            require(registered, 'Committed transaction has no current catalog entry', 3)
        elif not registered:
            require(self.file_hash(self.home / '对话目录.md') is None and
                    self.file_hash(self.home / '接手单元.md') is None,
                    'Rolled-back chat directory or handover was edited externally', 3)
        return {'status': journal['status'], 'kind': kind, 'transaction_ref': ref, 'already_recovered': True}

    def fusion_directory_before(self, current):
        prior = {}
        if current is not None:
            data = self.safe(self.project_baseline).read_bytes()
            require(digest(data) == current['sha256'], 'Project baseline changed since verification', 3)
            prior = json.loads(data)
        before = {f'{self.thread}/对话目录.md': prior.get('chat_indexes', {}).get(f'{self.thread}/对话目录.md'),
                  '项目目录.md': prior.get('project_index_sha256'),
                  '.状态/catalog.json': prior.get('catalog_sha256'),
                  '.状态/project-baseline.json': current['sha256'] if current else None}
        return prior, before

    def planned_baseline(self, value, outputs, kind, ref, prior):
        indexes = dict(prior.get('chat_indexes', {}))
        indexes[f'{self.thread}/对话目录.md'] = digest(outputs[f'{self.thread}/对话目录.md'])
        return encode({'schema_version': value['schema_version'], 'revision': value['revision'],
                       'catalog_sha256': digest(outputs['.状态/catalog.json']),
                       'project_index_sha256': digest(outputs['项目目录.md']), 'chat_indexes': indexes,
                       'thread_id': self.thread, 'kind': kind, 'transaction_ref': ref})

    def publish_distillation(self, s, snap):
        value, current = self.catalog_baseline()
        plan = snap['publication_plan']
        require(plan['baseline'] == current, 'Publication baseline changed; prepare and review again', 3)
        require(self.assign_distillation(s, s['coverage']) == s['distill_assignment'],
                'Distillation predecessor changed', 3)
        self.verify_distill_formal(s, value)
        batch = s['batch_id']
        outputs = {}
        for a in plan['artifacts']:
            if a['target'] is not None:
                data = self.safe(self.home / a['path']).read_bytes()
                require(digest(data) == a['sha256'], 'Prepared artifact changed', 3)
                outputs[a['target']] = data
        destinations = self.distill_targets(s['distill_assignment'])
        assignment = s['distill_assignment']
        number, anchor = assignment['number'], s['coverage']['end']
        final = json.loads(json.dumps(s))
        publication = {'batch_id': batch, 'unit_model': 'incremental_v1', 'unit_id': batch,
                       'number': number, 'phase_number': number, 'anchor': anchor,
                       'previous_unit_id': assignment['previous_unit_id'], 'content_hash': snap['content_hash'],
                       'formal_hashes': {destinations[role].split('/', 1)[1]: digest(outputs[destinations[role]])
                                         for role in ('stage', 'handover', 'chat_directory')},
                       'artifact_hashes': {a['artifact_id']: a['sha256'] for a in plan['artifacts']}}
        final.update(status='published', phase_number=number, distill_number=number, published_anchor=anchor,
                     updated_at=now(), revision=s['revision'] + 1)
        final['publications'].append(publication)
        prior, before = self.fusion_directory_before(current)
        state_target = f'{self.thread}/.状态/state.json'
        before[destinations['stage']] = None
        before[destinations['handover']] = self.previous_handover_hash(s)
        before[state_target] = digest(encode(s))
        baseline = self.planned_baseline(json.loads(outputs['.状态/catalog.json']), outputs, 'distill', batch, prior)
        targets = [*outputs.items(), ('.状态/project-baseline.json', baseline), (state_target, encode(final))]
        self.start_fusion_transaction('distill', batch, targets, before, number=number, anchor=anchor,
                                      content_hash=snap['content_hash'])
        return {'status': 'published', 'batch_id': batch, 'publication': publication}

    def recover(self, batch, mode):
        self.batch_dir(batch)
        location = self.fusion_location('distill', batch)
        if any(self.safe(location / name).exists() for name in ('journal.json', 'started.json')):
            result = self.fusion_recover('distill', batch, mode)
            return dict(result, batch_id=batch)
        require(self.journal_path.exists(), 'No publication journal', 3)
        journal = read_json(self.journal_path)
        self.validate_journal(journal)
        require(journal['batch_id'] == batch and journal['thread_id'] == self.thread, 'Journal identity mismatch', 3)
        if journal['status'] != 'pending':
            self.verify_terminal(journal)
            return {'status': journal['status'], 'batch_id': batch, 'already_recovered': True}
        require(mode in ('complete', 'rollback'), 'Unknown recovery mode')
        return self.apply_journal(journal, mode)

    def validate_journal(self, journal):
        try:
            self._validate_journal(journal)
        except (KeyError, TypeError, ValueError) as exc:
            raise StoreError('Malformed publication journal: ' + str(exc), 3) from exc

    def _validate_journal(self, journal):
        batch = journal['batch_id']
        self.batch_dir(batch)
        require(journal.get('schema_version') == '0.2' and
                journal.get('status') in ('pending', 'committed', 'rolled_back') and
                isinstance(journal.get('transaction_id'), str) and
                re.fullmatch(r'[0-9a-f]{32}', journal['transaction_id']) and
                isinstance(journal.get('created_at'), str) and
                journal['thread_id'] == self.thread and isinstance(journal.get('operations'), list) and
                len(journal['operations']) == 6, 'Invalid publication journal schema/status/identity', 3)
        targets = [op['target'] for op in journal['operations']]
        require(re.fullmatch(re.escape(self.thread) + r'/阶段单元/阶段-[0-9]{3,}\.md', targets[0]) and
                targets[1:] == [self.thread + '/接手单元.md', self.thread + '/对话目录.md',
                                '项目目录.md', '.状态/project-baseline.json',
                                self.thread + '/.状态/state.json'], 'Invalid journal target layout', 3)
        for index, op in enumerate(journal['operations']):
            require(op['snapshot'] == f'{self.thread}/.候选/{batch}/.发布快照/{index}' and
                    op['backup'] == (f'{self.thread}/.恢复备份/{batch}/{index}' if op['before'] is not None else None),
                    'Invalid journal source layout', 3)
            require(isinstance(op['after'], str) and re.fullmatch(r'[0-9a-f]{64}', op['after']) and
                    (op['before'] is None or isinstance(op['before'], str) and re.fullmatch(r'[0-9a-f]{64}', op['before'])),
                    'Invalid journal content hash', 3)

    def receipt_path(self, journal):
        return self.safe(self.home / '.状态/receipts' / (journal['transaction_id'] + '.json'))

    def journal_digest(self, journal):
        return digest(encode({k: journal[k] for k in ('schema_version', 'thread_id', 'batch_id',
                                                     'transaction_id', 'created_at', 'operations')}))

    def verify_terminal(self, journal, *, state=None):
        self.validate_journal(journal)
        path = self.receipt_path(journal)
        require(path.is_file(), 'Terminal journal has no verified completion receipt', 3)
        receipt = read_json(path)
        require(receipt.get('journal_sha256') == self.journal_digest(journal) and
                receipt.get('outcome') == journal['status'], 'Journal and completion receipt disagree', 3)
        s = self.load() if state is None else state
        require(s is not None, 'Terminal journal has no archive state', 3)
        publication = next((p for p in s['publications'] if p['batch_id'] == journal['batch_id']), None)
        if journal['status'] == 'committed':
            require(publication is not None and publication == receipt.get('publication') and
                    s['phase_number'] >= publication['phase_number'], 'Terminal journal contradicts publication record', 3)
            # The latest approved revision of each stage owns its formal bytes.
            # Earlier publications remain bound to their receipts and recovery backups.
            op = journal['operations'][0]
            latest = next(p for p in reversed(s['publications']) if p['phase_number'] == publication['phase_number'])
            require(self.file_hash(self.root / op['target']) == latest['formal_hashes'][op['target'].split('/', 1)[1]],
                    'Committed stage missing/changed', 3)
            if s['publications'][-1]['batch_id'] == publication['batch_id']:
                require(s['published_anchor'] == publication['anchor'], 'Committed anchor mismatch', 3)
        else:
            require(publication is None, 'Rollback journal contradicts publication record', 3)

    def apply_journal(self, journal, mode):
        self.validate_journal(journal)
        receipt_path = self.receipt_path(journal)
        if receipt_path.exists():
            # A crash after receipt but before terminal flag must finish the same direction only.
            receipt = read_json(receipt_path)
            outcome = 'committed' if mode == 'complete' else 'rolled_back'
            require(receipt.get('journal_sha256') == self.journal_digest(journal) and
                    receipt.get('outcome') == outcome, 'Transaction already completed in another direction', 3)
        # Preflight all files before making further changes, including snapshot/backup corruption.
        for op in journal['operations']:
            target = self.safe(self.root / op['target'])
            require(self.file_hash(target) in (op['before'], op['after']), 'Recovery target edited externally; needs user reconciliation', 3)
            source = self.root / (op['snapshot'] if mode == 'complete' else (op['backup'] or op['snapshot']))
            expected = op['after'] if mode == 'complete' or op['backup'] is None else op['before']
            require(self.file_hash(source) == expected, 'Recovery snapshot/backup changed; needs user reconciliation', 3)
        ops = journal['operations'] if mode == 'complete' else list(reversed(journal['operations']))
        for op in ops:
            target = self.safe(self.root / op['target'])
            expected = op['after'] if mode == 'complete' else op['before']
            if self.file_hash(target) == expected:
                continue
            if expected is None:
                self.safe(target).unlink()
            else:
                source = self.safe(self.root / (op['snapshot'] if mode == 'complete' else op['backup']))
                self.write(target, source.read_bytes())
        outcome = 'committed' if mode == 'complete' else 'rolled_back'
        s = self.load()
        receipt = {'journal_sha256': self.journal_digest(journal), 'outcome': outcome,
                   'publication': next((p for p in s['publications'] if p['batch_id'] == journal['batch_id']), None),
                   'finished_at': now()}
        self.write(receipt_path, encode(receipt))
        journal['status'] = outcome
        journal['finished_at'] = now()
        self.write(self.journal_path, encode(journal))
        return {'status': 'published' if mode == 'complete' else 'awaiting_approval',
                'batch_id': journal['batch_id'], 'recovery': mode}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise StoreError(message, 2)


def main():
    op = thread = batch = None
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('--project', required=True)
        parser.add_argument('--thread', required=True)
        subs = parser.add_subparsers(dest='operation', required=True)
        subs.add_parser('status')
        begin = subs.add_parser('begin')
        begin.add_argument('--coverage-file', required=True)
        begin.add_argument('--forked-from')
        begin.add_argument('--protect-compaction', action='store_true')
        for name in ['save-material', 'save-candidate', 'prepare-publication', 'record-review', 'record-approval', 'publish', 'recover', 'cancel', 'ack-interruption']:
            p = subs.add_parser(name)
            p.add_argument('--batch', required=True)
            if name == 'save-material':
                p.add_argument('--source', required=True); p.add_argument('--purpose', required=True)
                p.add_argument('--large-approval-file')
                p.add_argument('--revision-mode', choices=['autonomous', 'user'], default='autonomous')
                p.add_argument('--instruction-file')
            elif name == 'save-candidate':
                p.add_argument('--stage', required=True); p.add_argument('--handover', required=True)
                p.add_argument('--metadata')
                p.add_argument('--revision-mode', choices=['autonomous', 'user'], default='autonomous')
                p.add_argument('--instruction-file')
            elif name == 'record-review':
                p.add_argument('--review-file', required=True)
            elif name == 'prepare-publication':
                p.add_argument('--revision-mode', choices=['autonomous', 'user'], default='autonomous')
                p.add_argument('--instruction-file')
            elif name == 'record-approval':
                p.add_argument('--approval-file', required=True)
            elif name == 'recover':
                p.add_argument('--mode', choices=['complete', 'rollback'], default='complete')
            elif name == 'cancel':
                p.add_argument('--reason', required=True)
            elif name == 'ack-interruption':
                p.add_argument('--instruction-file', required=True)
        values = vars(parser.parse_args())
        op = values.pop('operation'); project = values.pop('project'); thread = values.pop('thread')
        batch = values.get('batch')
        result = Store(project, thread).execute(op, **values)
        print(json.dumps({'ok': True, 'operation': op, 'thread_id': thread, 'batch_id': result.get('batch_id', batch),
                          'status': result.get('status'), 'error': None, **result}, ensure_ascii=False))
        return 0
    except (StoreError, OSError, ValueError, KeyError, TypeError) as exc:
        code = exc.code if isinstance(exc, StoreError) else 4
        print(json.dumps({'ok': False, 'operation': op, 'thread_id': thread, 'batch_id': batch,
                          'status': None, 'error': str(exc)}, ensure_ascii=False))
        return code


if __name__ == '__main__':
    sys.exit(main())
