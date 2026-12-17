"""Sequential browser intake and offline research-only extraction. No promotion."""
from datetime import date
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_LIMIT = 4096


def valid_day(value):
    if type(value) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError()
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError()
    return value


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def child(command, timeout):
    completed = subprocess.run(command, cwd=ROOT, timeout=timeout,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
        capture_output=True, encoding='utf-8', errors='strict', check=False)
    if completed.returncode != 0 or completed.stderr:
        raise ValueError()
    raw = completed.stdout
    if type(raw) is not str or len(raw.encode('utf-8')) > OUTPUT_LIMIT:
        raise ValueError()
    obj = json.loads(raw, object_pairs_hook=unique_object,
                     parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    if type(obj) is not dict:
        raise ValueError()
    return obj


def pdf_state(obj, day):
    if obj.get('target_day') != day:
        raise ValueError()
    if obj.get('status') == 'SKIPPED':
        if set(obj) != {'status', 'target_day', 'reason'}:
            raise ValueError()
        if obj['reason'] == 'REVIEW_EXISTING_CANONICAL':
            return 'EXISTING_CANONICAL'
        if obj['reason'] == 'REVIEW_EXISTING_INBOX':
            return 'EXISTING_INBOX'
        raise ValueError()
    if (set(obj) != {'status', 'target_day', 'browser_download', 'import', 'bytes', 'sha256'}
            or obj['status'] != 'SUCCESS'
            or obj['browser_download'] not in ('DOWNLOADED', 'ALREADY_DOWNLOADED')
            or obj['import'] not in ('IMPORTED', 'ALREADY_IMPORTED')
            or type(obj['bytes']) is not int or not 100 <= obj['bytes'] <= 8 * 1024 * 1024
            or type(obj['sha256']) is not str
            or not re.fullmatch('[0-9a-f]{64}', obj['sha256'])):
        raise ValueError()
    return obj['import']


def intake(day):
    result = dict(status='FAILED_ARGUMENTS', day=None, pdf_state='NOT_RUN',
                  candidate_state='NOT_RUN', record_count=0,
                  training_allowed=False, scoring_allowed=False)
    try:
        result['day'] = valid_day(day)
    except (ValueError, TypeError):
        return result
    result['status'] = 'FAILED_PDF'
    result['pdf_state'] = 'FAILED'
    try:
        obj = child(['node', 'scripts/download_jpx_visible_chrome.cjs', '--day', day], 90)
        result['pdf_state'] = pdf_state(obj, day)
        if result['pdf_state'] == 'EXISTING_CANONICAL':
            result['status'] = 'SKIPPED_EXISTING_CANONICAL'
            return result
        result['status'] = 'FAILED_CANDIDATE'
        result['candidate_state'] = 'FAILED'
        obj = child([sys.executable, '-B', '-m',
                     'scripts.extract_jpx_core6_candidate_offline', '--day', day], 50)
        if (set(obj) != {'status', 'record_count', 'saved_count'}
                or obj['status'] not in ('CAPTURED', 'ALREADY_CAPTURED')
                or type(obj['record_count']) is not int or obj['record_count'] != 6
                or type(obj['saved_count']) is not int
                or obj['saved_count'] != int(obj['status'] == 'CAPTURED')):
            raise ValueError()
        result.update(status='SUCCESS', candidate_state=obj['status'], record_count=6)
    except Exception:
        # Never echo exceptions, subprocess stdout/stderr, prices, or paths.
        pass
    return result


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    day = args[1] if len(args) == 2 and args[0] == '--day' else None
    result = intake(day)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result['status'] in ('SUCCESS', 'SKIPPED_EXISTING_CANONICAL') else 1


if __name__ == '__main__':
    raise SystemExit(main())
