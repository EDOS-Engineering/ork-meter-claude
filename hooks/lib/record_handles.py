"""Bounded schema-only descriptions; the exact received JSON remains recoverable."""
import hashlib
import json
import os
import shlex


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# A result this small costs less whole than a handle plus the call that selects its records.
MIN_BYTES = 4 * 1024
# A wrapped array: one object around the records, as many MCP servers reply
# ({"success":true,"data":{"count":30,"entries":[...]}}). The array is looked for this many keys deep, and
# what is left of the object (its envelope) is delivered whole, so it has to be small.
WRAP_DEPTH = 3
ENVELOPE_BYTES = 1024
WITHHELD = '[%d records: values withheld]'


class Number:
    def __init__(self, token):
        self.token = token


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError('non-JSON constant')


def is_records(value):
    return (isinstance(value, list) and 16 <= len(value) <= 5000
            and all(isinstance(row, dict) and row for row in value))


def record_arrays(value, path=()):
    """Paths of the record arrays inside the object ``value``, at most ``WRAP_DEPTH`` keys deep."""
    found = []
    for key, child in value.items():
        if is_records(child):
            found.append(path + (key,))
        elif isinstance(child, dict) and len(path) + 1 < WRAP_DEPTH:
            found.extend(record_arrays(child, path + (key,)))
    return found


def plain(value):
    """``value`` as json.dumps takes it: a number token becomes the number it spells. An integer too long
    for a double to hold exactly is refused, so the envelope never shows a value the server did not send."""
    if isinstance(value, Number):
        token = value.token
        if token.lstrip('-').isdigit():
            if len(token.lstrip('-')) > 15:
                raise ValueError('integer too long to restate')
            return int(token)
        return float(token)
    if isinstance(value, dict):
        return {key: plain(child) for key, child in value.items()}
    if isinstance(value, list):
        return [plain(child) for child in value]
    return value


def pointer(path):
    """RFC 6901 JSON pointer to ``path``."""
    return ''.join('/' + key.replace('~', '~0').replace('/', '~1') for key in path)


def inspect(text):
    """What a handle says about ``text``: its records' schema, and for a wrapped array where the records
    are and the rest of the object. None when ``text`` is not one record array, bare or wrapped once."""
    if not isinstance(text, str) or len(text) > 1024 * 1024 or not text.lstrip().startswith(('[', '{')):
        return None
    try:
        raw = text.encode('utf-8')
        if len(raw) > 1024 * 1024:
            return None
        document = json.loads(text, object_pairs_hook=unique, parse_int=Number,
                              parse_float=Number, parse_constant=invalid_constant)
        wrapped = {}
        if isinstance(document, dict):
            paths = record_arrays(document)
            if len(paths) != 1:   # none, or more than one: which array a handle would stand for is a guess
                return None
            holder = document
            for key in paths[0][:-1]:
                holder = holder[key]
            rows = holder[paths[0][-1]]
            holder[paths[0][-1]] = WITHHELD % len(rows)
            envelope = plain(document)
            if len(json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > ENVELOPE_BYTES:
                return None
            wrapped = {'records_pointer': pointer(paths[0]), 'envelope': envelope}
        else:
            rows = document
        if not is_records(rows):
            return None
        fields = {}
        for row in rows:
            for key, value in row.items():
                kind = ('number' if isinstance(value, Number) else 'null' if value is None else
                        'boolean' if type(value) is bool else 'string' if isinstance(value, str) else
                        'array' if isinstance(value, list) else 'object')
                field = fields.setdefault(key, {'types': set(), 'present': 0})
                field['types'].add(kind)
                field['present'] += 1
            if len(fields) > 32:
                return None
        schema = {key: {'types': sorted(value['types']), 'present': value['present']}
                  for key, value in sorted(fields.items())}
        if len(json.dumps(schema).encode('utf-8')) > 2048:
            return None
        return {'record_count': len(rows), 'fields': schema,
                'source_sha256': hashlib.sha256(raw).hexdigest(), **wrapped}
    except (ValueError, RecursionError, UnicodeError, OverflowError):
        return None


def recovery_command(artifact_path, records=''):
    """The exact scripts/artifact.py call that selects records 0-2 of the artifact; ``records`` is the
    JSON pointer to a wrapped array.

    The artifact is one line of minified JSON, which Claude Code's Read cuts at
    2000 characters (#146), so the hint names a JSON selection instead. The
    store's scratchpad is the artifact's directory three levels up
    (``<scratchpad>/ork-meter/tool-output/<id>.txt``).
    """
    path = os.path.abspath(str(artifact_path))
    scratchpad = os.path.dirname(os.path.dirname(os.path.dirname(path)))
    identity = os.path.splitext(os.path.basename(path))[0]
    return ' '.join(['bash', shlex.quote(os.path.join(ROOT, 'hooks', 'py.sh').replace('\\', '/')),
                     '--script', 'scripts/artifact.py', '--scratchpad', shlex.quote(scratchpad.replace('\\', '/')),
                     '--id', identity, '--select-json',
                     shlex.quote(json.dumps({'pointers': [records + '/%d' % n for n in range(3)]},
                                            ensure_ascii=False, separators=(',', ':')))])


def describe(info, artifact_path, source_bytes):
    records = info.get('records_pointer', '')
    document = {'schema': 'ork-record-handle-v1', **info, 'values_included': False,
                'scope': 'received tool text only; upstream completeness unknown',
                'artifact_path': str(artifact_path),
                'recovery': ('The artifact is one line of JSON, too long for Read: parse it with local code, '
                             'or run the Select records command. Each pointer %s/N is record N (up to 16 pointers); '
                             'or pass {"filter":{"pointer":%s,"where":"/FIELD","equals":VALUE,"start":1,"limit":20}}.'
                             % (records, json.dumps(records, ensure_ascii=False)))}
    return ('Ork Meter structured records: values withheld; this is not an empty result.\n'
            + json.dumps(document, ensure_ascii=False, separators=(',', ':'))
            + '\nFull output: %s (%d bytes)' % (artifact_path, source_bytes)
            + '\nSelect records: ' + recovery_command(artifact_path, records))
