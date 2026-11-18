"""Check saved trial links, evidence copies and unpublished state, not prose quality."""
import argparse
import hashlib
import json
from pathlib import Path
import re


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--trial', type=Path, required=True)
    args = parser.parse_args()
    base = args.trial.resolve()
    ctx = json.loads((base / '运行上下文.json').read_text(encoding='utf-8'))
    project = Path(ctx['project'])
    home = project / '上下文维护' / ctx['thread_id']
    batch = home / '.候选' / ctx['batch_id']
    state = json.loads((home / '.状态/state.json').read_text(encoding='utf-8'))
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    assert state['thread_id'] == ctx['thread_id'] and state['batch_id'] == ctx['batch_id']
    assert state['reviews'] == {} and state['approval'] is None
    assert state['status'] == 'reviewing' and state['published_anchor'] is None
    assert state['phase_number'] == 0 and state['publications'] == []
    assert not (home / '接手单元.md').exists() and not (home / '对话目录.md').exists()
    assert not (project / '上下文维护/项目目录.md').exists()
    assert not (home / '.状态/journal.json').exists()
    links = []
    for name in ('stage.md', 'handover.md'):
        source = batch / name
        text = source.read_text(encoding='utf-8')
        obj = state['candidates']['objects']['stage' if name == 'stage.md' else 'handover']
        assert digest(source) == obj['sha256']
        for ref in re.findall(r'\]\(([^)]+)\)', text):
            target, _, fragment = ref.partition('#')
            dest = source.parent / target if target else source
            assert dest.is_file(), (source, ref)
            if fragment:
                assert f'id="{fragment}"' in dest.read_text(encoding='utf-8'), (source, ref)
            links.append({'from': name, 'link': ref})
    manifest = batch / 'materials.json'
    assert digest(manifest) == state['candidates']['objects']['materials']['sha256']
    materials = json.loads(manifest.read_text(encoding='utf-8'))['items']
    for item in materials:
        assert digest(home / item['saved_path']) == item['sha256']
    assert not (base / '输入/导出约定.txt').exists()
    assert (base / '输入/导出约定-已移动.txt').is_file()
    print(json.dumps({'saved_state_and_links_verified': True, 'links_checked': len(links),
        'material_copies_checked': len(materials), 'checks_and_approval_empty': True,
        'formal_outputs_absent': True, 'published_anchor': state['published_anchor'],
        'scope': 'mechanical artifact checks only; semantic coverage and client gate behavior NOT certified'},
        ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
