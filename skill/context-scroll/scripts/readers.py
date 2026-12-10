"""Local inspection and bounded extraction. This module issues no delivery receipts."""
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree as ET


class Unsupported(ValueError):
    pass


def normalize_range(value):
    if not isinstance(value, dict):
        raise ValueError('range must be an object')
    kind = value.get('kind')
    if kind == 'full' and set(value) == {'kind'}:
        return {'kind': 'full'}
    if kind in ('lines', 'pages', 'frames') and set(value) == {'kind', 'start', 'end'}:
        start, end = value['start'], value['end']
        if type(start) is int and type(end) is int and 1 <= start <= end:
            return dict(value)
    if kind == 'section' and set(value) == {'kind', 'heading_path'}:
        headings = value['heading_path']
        if isinstance(headings, list) and headings and all(isinstance(x, str) and x.strip() for x in headings):
            return dict(value)
    raise ValueError('range needs exact full, line, page, frame or heading coordinates')


def _section(lines, heading_path):
    stack, choices, marks = [], [], []
    fence = None
    for i, line in enumerate(lines):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r'^ {0,3}(#{1,6})[ \t]+(.+?)\s*$', line)
        if not heading:
            continue
        level = len(heading[1])
        title = re.sub(r'\s+#+\s*$', '', heading[2])
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        marks.append((i, level))
        if [x[1] for x in stack] == heading_path:
            choices.append((i, level))
    if len(choices) != 1:
        raise Unsupported('Heading path is missing or ambiguous')
    start, level = choices[0]
    end = next((i for i, n in marks if i > start and n <= level), len(lines))
    return {'kind': 'lines', 'start': start + 1, 'end': end}


def _slice(text, span):
    lines = text.splitlines(keepends=True)
    if span['kind'] == 'full':
        return text, span, len(lines)
    if span['kind'] == 'section':
        span = _section(lines, span['heading_path'])
    if span['kind'] != 'lines' or span['end'] > len(lines):
        raise Unsupported('Requested lines are outside supported source')
    return ''.join(lines[span['start'] - 1:span['end']]), span, len(lines)


def _docx(data):
    namespace = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with ZipFile(io.BytesIO(data)) as archive:
        part = archive.getinfo('word/document.xml')
        if part.file_size > 32 * 1024 * 1024:
            raise Unsupported('DOCX body part exceeds extraction limit')
        root = ET.fromstring(archive.read(part))
    body = root.find(namespace + 'body')
    if body is None:
        raise Unsupported('Missing DOCX body')
    separators = {'tab': '\t', 'br': '\n', 'cr': '\n', 'noBreakHyphen': '\u2011', 'softHyphen': '\u00ad'}
    return '\n'.join(''.join(node.text or '' if node.tag == namespace + 't'
                              else separators.get(node.tag.removeprefix(namespace), '')
                              for node in paragraph.iter())
                     for paragraph in body.iter(namespace + 'p'))


def _pdf_reader(data):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise Unsupported('PDF adapter unavailable; use an interpreter with pypdf') from exc
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise Unsupported('Encrypted PDF is unsupported')
        return reader
    except PyPdfError as exc:
        raise Unsupported('PDF cannot be parsed: ' + str(exc)) from exc


def inspect_pdf(source):
    try:
        data = Path(source).read_bytes()
        reader = _pdf_reader(data)
        return dict(status='ok', source_sha256=hashlib.sha256(data).hexdigest(), page_count=len(reader.pages))
    except (ValueError, OSError, RuntimeError) as exc:
        return dict(status='unavailable', reason=str(exc))


def _pdf(data, span):
    reader = _pdf_reader(data)
    from pypdf.errors import PyPdfError
    try:
        count = len(reader.pages)
        if not count or span['kind'] not in ('full', 'pages') or span.get('end', 0) > count:
            raise Unsupported('PDF text coordinates must be full or valid page ranges')
        start, end = span.get('start', 1), span.get('end', count)
        chunks = [reader.pages[i].extract_text() or '' for i in range(start - 1, end)]
    except PyPdfError as exc:
        raise Unsupported('PDF cannot be parsed: ' + str(exc)) from exc
    missing = [i for i, text in enumerate(chunks, start) if not text.strip()]
    if missing:
        raise Unsupported('Pages have no extractable text (blank or scanned): ' + ','.join(map(str, missing)))
    return '\n\f\n'.join(chunks), {'page_count': count, 'extractor': 'pypdf'}


def _text_extractor(source):
    return {'.pdf': 'pypdf', '.docx': 'ooxml'}.get(Path(source).suffix.lower(), 'utf8')


def extract_text(source, read_option):
    source = Path(source)
    sha = None
    try:
        span = normalize_range(read_option.get('range', {'kind': 'full'}))
        mode = read_option.get('mode', 'text')
        if mode not in ('text', 'transcript'):
            raise Unsupported('Requested mode does not extract text')
        requested = dict(read_option, mode=mode, range=span)
        data = source.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        extractor = _text_extractor(source)
        details = {}
        if extractor == 'pypdf':
            text, details = _pdf(data, span)
            extent = details['page_count']
        elif extractor == 'ooxml':
            text, span, extent = _slice(_docx(data), span)
            details = {'extractor': 'ooxml', 'coverage': 'main document paragraphs and table cells',
                       'excluded': ['headers', 'footers', 'footnotes', 'embedded media']}
        else:
            text = data.decode('utf-8-sig')
            if '\x00' in text:
                raise Unsupported('Binary or non-UTF-8 text')
            text, span, extent = _slice(text, span)
        evidence = dict(schema_version='text-scope-1', source_sha256=sha, read_option=requested,
                        actual_range=span, extractor=extractor, extent=extent)
        return dict(status='ok', text=text, source_sha256=sha, actual_range=span,
                    read_option=read_option, range_evidence=evidence, **details)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, BadZipFile, ET.ParseError, RuntimeError) as exc:
        return dict(status='unavailable', reason=str(exc), source_sha256=sha, read_option=read_option)


def matches_text_scope(evidence, source_sha256, read_option):
    """Check a recorded extraction scope without opening the source."""
    if (not isinstance(evidence, dict) or evidence.get('schema_version') != 'text-scope-1'
            or evidence.get('source_sha256') != source_sha256 or evidence.get('read_option') != read_option
            or not isinstance(read_option, dict) or read_option.get('mode') != 'text'):
        return False
    extent = evidence.get('extent')
    if type(extent) is not int or extent < 0:
        return False
    extractor = evidence.get('extractor')
    if extractor not in ('utf8', 'ooxml', 'pypdf'):
        return False
    try:
        requested = normalize_range(read_option.get('range'))
        actual = normalize_range(evidence.get('actual_range'))
    except ValueError:
        return False
    if requested['kind'] == 'full':
        return actual == requested and (extractor != 'pypdf' or extent > 0)
    coordinates = 'pages' if extractor == 'pypdf' else 'lines'
    return (actual['kind'] == coordinates and actual['end'] <= extent
            and (actual == requested or requested['kind'] == 'section' and coordinates == 'lines'))


def matches_registered_text_scope(evidence, material, read_option):
    """Cross-check extraction evidence against independent catalog attributes."""
    if not matches_text_scope(evidence, material['sha256'], read_option):
        return False
    extractor = _text_extractor(material['source_path'])
    size = material.get('bytes')
    if evidence['extractor'] != extractor or type(size) is not int or size < 0:
        return False
    media = (material.get('media_type') or '').partition(';')[0].strip().lower()
    unspecified = media in ('', 'application/octet-stream')
    if extractor == 'pypdf':
        return size > 0 and (unspecified or media == 'application/pdf')
    if extractor == 'ooxml':
        return size > 0 and (unspecified or
                             media == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    textual = (media.startswith('text/') or media.endswith(('+json', '+xml')) or media in (
        'application/json', 'application/xml', 'application/javascript', 'application/x-javascript',
        'application/yaml', 'application/x-yaml', 'application/sql', 'application/x-python-code', 'application/x-sh',
    ))
    # Each line in the decoded UTF-8 source consumes at least one source byte.
    return (unspecified or textual) and evidence['extent'] <= size


def _dimensions(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n') and data[12:16] == b'IHDR':
        return struct.unpack('>II', data[16:24])
    if data[:2] != b'\xff\xd8':
        raise Unsupported('Unsupported image header')
    stream = io.BytesIO(data[2:])
    while stream.read(1) == b'\xff':
        marker = stream.read(1)
        while marker == b'\xff':
            marker = stream.read(1)
        if not marker or marker in (b'\xd9', b'\xda'):
            break
        size, = struct.unpack('>H', stream.read(2))
        if size < 2:
            break
        if marker[0] in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
            _, height, width = struct.unpack('>BHH', stream.read(5))
            return width, height
        stream.seek(size - 2, io.SEEK_CUR)
    raise Unsupported('JPEG dimensions unavailable')


def inspect_media(source):
    source = Path(source).resolve()
    try:
        if source.suffix.lower() in ('.png', '.jpg', '.jpeg'):
            data = source.read_bytes()
            width, height = _dimensions(data)
            result = {'kind': 'image', 'source_sha256': hashlib.sha256(data).hexdigest()}
        else:
            executable = shutil.which('ffprobe')
            if executable is None:
                raise Unsupported('ffprobe unavailable')
            with source.open('rb') as stream:
                before = hashlib.file_digest(stream, 'sha256').hexdigest()
            probe = subprocess.run([executable, '-v', 'error', '-protocol_whitelist', 'file',
                                    '-show_streams', '-show_format', '-of', 'json', str(source)],
                                   check=True, capture_output=True, timeout=20)
            info = json.loads(probe.stdout)
            with source.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != before:
                    raise Unsupported('Source changed during inspection')
            video = next(s for s in info['streams'] if s.get('codec_type') == 'video')
            width, height = video['width'], video['height']
            duration = float(info['format']['duration'])
            if not 0 < duration < float('inf'):
                raise Unsupported('Video duration unavailable')
            result = {'kind': 'video', 'source_sha256': before, 'duration_seconds': duration,
                      'subtitle_streams': [s['index'] for s in info['streams'] if s.get('codec_type') == 'subtitle']}
        if width <= 0 or height <= 0:
            raise Unsupported('Invalid media dimensions')
        return dict(result, status='ok', width=width, height=height)
    except (ValueError, KeyError, OSError, struct.error, StopIteration, subprocess.SubprocessError) as exc:
        return {'status': 'unavailable', 'reason': str(exc) or 'No video track'}



def inspect_subtitle(source, stream):
    """Count subtitle text bytes locally without returning subtitle text."""
    if type(stream) is not int or stream < 0:
        raise ValueError('Subtitle stream must be a nonnegative stream index')
    source = Path(source).resolve()
    executable = shutil.which('ffmpeg')
    if not executable:
        return {'status': 'unavailable', 'reason': 'ffmpeg unavailable'}
    try:
        with source.open('rb') as file:
            before = hashlib.file_digest(file, 'sha256').hexdigest()
        result = subprocess.run([executable, '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
                                 '-i', str(source), '-map', f'0:{stream}', '-f', 'srt', 'pipe:1'],
                                capture_output=True, check=True, timeout=20)
        with source.open('rb') as file:
            after = hashlib.file_digest(file, 'sha256').hexdigest()
        if before != after:
            raise Unsupported('Video changed during subtitle inspection')
        paragraphs = re.split(r'\r?\n\r?\n', result.stdout.decode('utf-8').strip())
        content = '\n'.join('\n'.join(p.splitlines()[2:]) for p in paragraphs)
        if not content.strip():
            raise Unsupported('Subtitle track has no extractable text')
        return dict(status='ok', source_sha256=before, subtitle_stream=stream,
                    subtitle_utf8_bytes=len(content.encode('utf-8')))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'status': 'unavailable', 'reason': str(exc)}
