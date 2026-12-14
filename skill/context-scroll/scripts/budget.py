"""Size estimates and read-only observation of measured Codex window usage."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path


def _count(value):
    return type(value) is int and value >= 0


def estimate(profile, option=None, source_sha256=None, bounds=None, method=None, reason=None):
    lower, upper = bounds if bounds is not None else (None, None)
    if bounds is not None and not (_count(lower) and _count(upper) and lower <= upper):
        raise ValueError('Invalid estimate interval')
    return dict(kind='estimated' if bounds is not None else 'unknown', lower=lower, upper=upper,
                counter_id=None, target_model=profile.get('target_model'), source_sha256=source_sha256,
                read_option=option, method=method, assumptions=[], reason=reason)


def estimate_text(text, counter, profile):
    result = estimate(profile, profile.get('read_option'), profile.get('source_sha256'),
                      reason='Verified tokenizer mapping or counter is unavailable')
    if counter is None or profile.get('tokenizer_verified') is not True or not all(
            isinstance(profile.get(k), str) and profile[k].strip() for k in ('target_model', 'tokenizer_id')):
        return result
    import re
    from readers import normalize_range
    source_hash = profile.get('source_sha256')
    option = profile.get('read_option')
    if not isinstance(source_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', source_hash):
        return dict(result, reason='Exact counts need a bound source SHA256')
    try:
        if not isinstance(option, dict) or option.get('mode') not in ('text', 'transcript', 'metadata'):
            raise ValueError('Not a text mode')
        normalize_range(option.get('range'))
    except ValueError:
        return dict(result, reason='Exact counts need a bound reading mode and range')
    value = counter(text)
    if not _count(value):
        raise ValueError('Counter must return a nonnegative integer')
    return dict(result, kind='exact_text', lower=value, upper=value, counter_id=profile['tokenizer_id'],
                method=profile.get('text_counter_method') or 'verified adapter',
                assumptions=['Counts extracted text only; wrapper is separate'], reason=None)


def estimate_media(metadata, read_option, profile):
    sha = metadata.get('source_sha256')
    mode = read_option.get('mode')
    rule = profile.get('image_rule')
    unknown = estimate(profile, read_option, sha, reason='No supported versioned media rule or plan')
    if metadata.get('status') != 'ok' or not sha:
        return unknown
    frames = 1
    if mode in ('sampled_frames', 'transcript'):
        if metadata['kind'] != 'video':
            return unknown
        if mode == 'transcript':
            stream = read_option.get('subtitle_stream')
            size = metadata.get('subtitle_utf8_bytes')
            basis = profile.get('text_byte_bound_basis')
            if (type(stream) is not int or stream not in metadata['subtitle_streams']
                    or stream != metadata.get('subtitle_stream') or not _count(size) or not basis):
                return unknown
            return dict(estimate(profile, read_option, sha, (0, size), 'subtitle UTF-8 byte upper bound'),
                        assumptions=[basis, 'Specified original subtitle stream, text only'])
        span = read_option.get('range', {})
        if span.get('kind') != 'frames':
            return unknown
        from readers import normalize_range
        span = normalize_range(span)
        frames = span['end'] - span['start'] + 1
        step = read_option.get('sample_step_seconds')
        if type(step) not in (int, float) or not 0 < step <= metadata['duration_seconds'] or (
                span['end'] - 1) * step >= metadata['duration_seconds']:
            return unknown
    elif mode != 'image' or metadata['kind'] != 'image':
        return unknown
    if not isinstance(rule, dict) or not profile.get('image_rule_basis') or not profile.get('target_model'):
        return unknown
    if rule.get('method') != 'tile_interval' or rule.get('basis') not in ('billing', 'window'):
        return unknown
    if rule['basis'] == 'billing':
        return dict(unknown, reason='Billing rule is not verified for context occupancy',
                    assumptions=[profile['image_rule_basis']])
    fields = ('tile_size', 'base_lower', 'base_upper', 'tile_lower', 'tile_upper')
    if not all(_count(rule.get(k)) for k in fields) or not rule['tile_size']:
        return unknown
    tile = rule['tile_size']
    tiles = ((metadata['width'] + tile - 1) // tile) * ((metadata['height'] + tile - 1) // tile)
    bounds = tuple(frames * (rule['base_' + side] + tiles * rule['tile_' + side]) for side in ('lower', 'upper'))
    return dict(estimate(profile, read_option, sha, bounds, 'window tile interval'),
                assumptions=[profile['image_rule_basis'], 'Original dimensions and explicit image sampling plan'])


def assess_budget(estimates, context, reserve_tokens):
    if not _count(reserve_tokens):
        raise ValueError('reserve_tokens must be a nonnegative integer')
    for item in estimates:
        lo, hi = item.get('lower'), item.get('upper')
        if (lo is not None and not _count(lo) or hi is not None and not _count(hi)
                or lo is not None and hi is not None and lo > hi):
            raise ValueError('Invalid estimate bounds')
    unknown = [e.get('item_id', str(i)) for i, e in enumerate(estimates)
               if e.get('lower') is None or e.get('upper') is None]
    lower = sum(e['lower'] for e in estimates) if all(e.get('lower') is not None for e in estimates) else None
    upper = sum(e['upper'] for e in estimates) if all(e.get('upper') is not None for e in estimates) else None
    used, window, compact = (context.get(k) for k in ('used_tokens', 'window_tokens', 'auto_compact_limit'))
    fresh = context.get('freshness') == 'fresh' and _count(used) and _count(window) and window > 0
    known_line = _count(compact) and compact > 0
    available = min(window, compact if known_line else window) - used - reserve_tokens if fresh else None
    if available is None:
        unknown.append('context_observation')
    known_floor = sum(e['lower'] for e in estimates if e.get('lower') is not None)
    if available is not None and known_floor > available:
        status = 'over_budget'
    elif available is None or unknown:
        status = 'unknown'
    elif upper <= available:
        status = 'fit'
    else:
        status = 'caution'
    return dict(status=status, added_lower=lower, added_upper=upper, available_after_reserve=available,
                remaining_after_read=available - upper if available is not None and upper is not None else None,
                compaction_safety=status if fresh and known_line else 'unknown',
                unknown_items=list(dict.fromkeys(unknown)), basis={'reserve_tokens': reserve_tokens, 'context': context.copy()})


def age_seconds(value):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(value)).total_seconds()
    except (ValueError, TypeError):
        return None


def observe_context(archive_home, expected_thread, profile):
    """Read an explicitly located root rollout; configuration is not a measurement."""
    target = profile.get('target_model')
    result = dict(thread_id=expected_thread, model=target, window_tokens=None, used_tokens=None,
                  observed_ref=None, observed_at=None, freshness='unknown', auto_compact_limit=None)
    locator = profile.get('transcript_path')
    ttl = profile.get('observation_max_age_seconds')
    if not locator or not _count(ttl) or not ttl:
        return dict(result, reason='Explicit transcript path and positive freshness bound are required')
    path = Path(locator)
    if not path.is_absolute():
        path = Path(archive_home) / path
        if not path.resolve().is_relative_to(Path(archive_home).resolve()):
            return dict(result, reason='Transcript outside archive home')
    try:
        with path.open('rb') as stream:
            first = json.loads(stream.readline(256 * 1024))
            meta = first['payload']
            if (first.get('type') != 'session_meta' or (meta.get('id') or meta.get('session_id')) != expected_thread
                    or meta.get('agent_path') not in (None, '/root') or meta.get('parent_thread_id')):
                return dict(result, reason='Wrong root transcript identity')
            total = stream.seek(0, 2)
            start = max(0, total - 1024 * 1024)
            stream.seek(start)
            if start:
                stream.readline()
            offset = stream.tell()
            rows = []
            while raw := stream.readline():
                if not raw.endswith(b'\n'):
                    return dict(result, reason='Transcript has an incomplete last record')
                rows.append((offset, json.loads(raw)))
                offset = stream.tell()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return dict(result, reason='Transcript unavailable: ' + str(exc))
    context, root_usage, count, count_ref = None, None, None, None
    waiting_for_count = False
    for offset, row in rows:
        if not isinstance(row, dict) or not isinstance(p := row.get('payload'), dict):
            continue
        typ = row.get('type')
        if typ == 'compacted' or typ == 'event_msg' and p.get('type') == 'task_started':
            context, root_usage, count = None, None, None
            waiting_for_count = False
        elif typ == 'turn_context':
            context, root_usage, count = p, None, None
            waiting_for_count = False
        elif typ == 'token_usage_record' and context and p.get('turn_id') == context.get('turn_id'):
            root_usage = p
            usage = p.get('usage')
            if not (context.get('turn_id') and p.get('root_turn_id') == context['turn_id']
                    and context.get('model') == target and p.get('model', target) == target
                    and all(p.get(k, expected_thread) == expected_thread for k in ('thread_id', 'session_id'))
                    and isinstance(usage, dict) and _count(usage.get('total_tokens'))):
                count = None
            waiting_for_count = True
        elif typ == 'event_msg' and p.get('type') == 'token_count' and root_usage and context:
            info = p.get('info')
            if not isinstance(info, dict):
                continue
            last, usage = info.get('last_token_usage'), root_usage.get('usage')
            if not isinstance(last, dict) or not isinstance(usage, dict):
                continue
            used, window = last.get('total_tokens'), info.get('model_context_window')
            if (context.get('turn_id') and root_usage.get('root_turn_id') == context.get('turn_id')
                    and context.get('model') == target and root_usage.get('model', target) == target
                    and all(root_usage.get(k, expected_thread) == expected_thread for k in ('thread_id', 'session_id'))
                    and _count(used) and used == usage.get('total_tokens') and _count(window) and window):
                compact = info.get('auto_compact_limit')
                count = dict(window_tokens=window, used_tokens=used,
                             observed_at=row.get('timestamp'), auto_compact_limit=compact if _count(compact) and compact else None)
                count_ref = f'{path}#byte={offset}'
                waiting_for_count = False
            else:
                count = None
    if count is None:
        return dict(result, reason='No matching current root-turn measurement')
    if waiting_for_count:
        # The latest usage can arrive before its matching count. Keep the earlier
        # window from this turn, with the newer usage as an occupancy floor.
        count['used_tokens'] = max(count['used_tokens'], root_usage['usage']['total_tokens'])
    age = age_seconds(count['observed_at'])
    freshness = 'fresh' if age is not None and 0 <= age <= ttl else 'stale'
    return dict(result, **count, observed_ref=count_ref, freshness=freshness)
