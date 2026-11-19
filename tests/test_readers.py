import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/context-scroll/scripts'))
from readers import extract_text


class TestReaders(unittest.TestCase):
    def test_section_remains_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / '中文 源.md'
            p.write_bytes('# 项目\n## 结论\n甲\n## 其它\n乙\n'.encode())
            result = extract_text(p, {'range': {'kind': 'section', 'heading_path': ['项目', '结论']}})
            self.assertEqual(result['text'], '## 结论\n甲\n')
            self.assertEqual(result['actual_range'], {'kind': 'lines', 'start': 2, 'end': 3})

    def test_docx_table_text_and_scope(self):
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / '测试.docx'
            document = """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
            <w:body><w:p><w:r><w:t>正文</w:t><w:tab/><w:t>继续</w:t><w:br/><w:t>换行</w:t><w:noBreakHyphen/><w:t>词</w:t><w:softHyphen/><w:t>尾</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>表格</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>"""
            with ZipFile(p, 'w') as archive:
                archive.writestr('word/document.xml', document.encode())
                archive.writestr('word/footnotes.xml', 'SYNTHETIC footnote')
            found = extract_text(p, {})
            self.assertEqual(found['text'], '正文\t继续\n换行‑词­尾\n表格')
            selected = extract_text(p, {'range': {'kind': 'lines', 'start': 2, 'end': 2}})
            self.assertEqual(selected['text'], '换行‑词­尾\n')
            self.assertIn('footnotes', found['excluded'])
            self.assertEqual(extract_text(p, {'range': {'kind': 'pages', 'start': 1, 'end': 1}})['status'], 'unavailable')

    def test_pdf_page_scope_and_protected_pages(self):
        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError:
            self.skipTest('Run with the existing PDF-capable runtime to exercise this adapter')
        import io
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def fixture(lines):
                objects = [
                    b'<< /Type /Catalog /Pages 2 0 R >>',
                    b'<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
                    b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
                    b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>',
                    b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
                ]
                for text in lines:
                    stream = b'BT /F1 12 Tf 10 30 Td (' + text + b') Tj ET'
                    objects.append(b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream')
                data = bytearray(b'%PDF-1.4\n')
                offsets = [0]
                for i, body in enumerate(objects, 1):
                    offsets.append(len(data))
                    data += b'%d 0 obj\n' % i + body + b'\nendobj\n'
                position = len(data)
                data += b'xref\n0 %d\n0000000000 65535 f \n' % len(offsets)
                data += b''.join(b'%010d 00000 n \n' % off for off in offsets[1:])
                data += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(offsets), position)
                return bytes(data)
            normal = root / '两 页.pdf'
            normal.write_bytes(fixture([b'First synthetic', b'Second synthetic']))
            found = extract_text(normal, {'range': {'kind': 'pages', 'start': 2, 'end': 2}})
            self.assertEqual(found['page_count'], 2)
            self.assertIn('Second synthetic', found['text'])
            self.assertNotIn('First synthetic', found['text'])
            scan = root / 'scanned.pdf'
            scan.write_bytes(fixture([b'', b'']))
            self.assertEqual(extract_text(scan, {})['status'], 'unavailable')
            writer = PdfWriter(clone_from=PdfReader(io.BytesIO(normal.read_bytes())))
            writer.encrypt('SYNTHETIC-password')
            encrypted = root / 'encrypted.pdf'
            writer.write(encrypted)
            self.assertIn('Encrypted', extract_text(encrypted, {})['reason'])

    def test_image_and_video_adapters(self):
        import shutil
        import subprocess
        from readers import inspect_media, inspect_subtitle
        from budget import estimate_media
        if not all(shutil.which(name) for name in ('ffmpeg', 'ffprobe')):
            self.skipTest('Local ffmpeg and ffprobe required')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for extension in ('png', 'jpg'):
                image = root / f'中文.{extension}'
                subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x24',
                                '-frames:v', '1', '-y', str(image)], check=True, capture_output=True)
                result = inspect_media(image)
                self.assertEqual((result['width'], result['height']), (32, 24))
            srt = root / 'test.srt'
            srt.write_bytes(b'1\n00:00:00,000 --> 00:00:01,000\nSYNTHETIC subtitle\n\n')
            video = root / '视频.mkv'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x24:d=2',
                            '-i', str(srt), '-c:v', 'mpeg4', '-c:s', 'srt', '-y', str(video)],
                           check=True, capture_output=True)
            metadata = inspect_media(video)
            self.assertEqual((metadata['width'], metadata['height']), (32, 24))
            self.assertGreaterEqual(metadata['duration_seconds'], 2)
            stream = metadata['subtitle_streams'][0]
            metadata.update(inspect_subtitle(video, stream))
            profile = dict(target_model='SYNTHETIC', text_byte_bound_basis='SYNTHETIC byte bound',
                           image_rule_basis='SYNTHETIC fixture window interval',
                           image_rule=dict(method='tile_interval', basis='window', tile_size=32,
                                           base_lower=10, base_upper=15, tile_lower=12, tile_upper=20))
            subtitle = estimate_media(metadata, dict(mode='transcript', subtitle_stream=stream,
                                                     range=dict(kind='full')), profile)
            frames = estimate_media(metadata, dict(mode='sampled_frames', sample_step_seconds=1,
                                                   range=dict(kind='frames', start=1, end=2)), profile)
            self.assertEqual(subtitle['upper'], len(b'SYNTHETIC subtitle'))
            self.assertEqual((frames['lower'], frames['upper']), (44, 70))
            profile['image_rule']['basis'] = 'billing'
            uncertain = estimate_media(result, dict(mode='image', range=dict(kind='full')), profile)
            self.assertEqual(uncertain['kind'], 'unknown')

    def test_ambiguous_markdown_and_bad_bytes_refuse_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / 'source.md'
            p.write_bytes(b'# Repeated\nfirst\n# Repeated\nsecond\n')
            finding = extract_text(p, {'range': {'kind': 'section', 'heading_path': ['Repeated']}})
            self.assertEqual(finding['status'], 'unavailable')
            p.write_bytes(b'\xff')
            self.assertEqual(extract_text(p, {})['status'], 'unavailable')
