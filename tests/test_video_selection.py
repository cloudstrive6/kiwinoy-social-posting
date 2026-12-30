"""Offline regression test. Run this file directly or under pytest."""
import ast
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {'agents/content.py': {'FOOTAGE': ['run_short',
                                   '_relatable_caption',
                                   '_descriptive_caption',
                                   '_caption_with_lore',
                                   '_hook_and_caption',
                                   '_plain_action_hook',
                                   '_hookify_observation',
                                   '_plain_caption',
                                   '_angle_caption',
                                   '_hook_candidates',
                                   'youtube_longform_meta'],
                       'GENERIC': ['generic_game_caption']},
 'agents/longform_auto.py': {'FOOTAGE': ['write_meta']},
 'agents/narration.py': {'SCRIPT': ['write_script']},
 'agents/reel_script.py': {'SCRIPT': ['run', 'run_commentary']},
 'tools/lore_short.py': {'CARD': ['_write_card', '_write_caption']}}


def test_video_prompts():
    choices = runpy.run_path(str(ROOT / "core/video_selection.py"))
    for rel, roles in TARGETS.items():
        module = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        writers = {fn: key for key, names in roles.items() for fn in names}
        found = set()
        for fn in module.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            choices_used = [x.attr for x in ast.walk(fn) if isinstance(x, ast.Attribute)
                            and isinstance(x.value, ast.Name) and x.value.id == "video_selection"]
            if fn.name not in writers:
                assert not choices_used, fn.name
                continue
            found.add(fn.name)
            assert choices_used == [writers[fn.name]]
            draft = next(x.value for x in ast.walk(fn) if isinstance(x, ast.Assign)
                         and getattr(x.targets[0], "id", "") == "prompt")
            assert isinstance(draft, ast.BinOp) and isinstance(draft.op, ast.Add)
            while isinstance(draft, ast.BinOp) and isinstance(draft.op, ast.Add):
                draft = draft.left
            assert draft.attr == writers[fn.name], fn.name
            instruction = choices[writers[fn.name]]
            assert "Per-video creative selection v1" in instruction
            assert "Compare two approaches" in instruction
            assert "Keep this comparison internal" in instruction
        assert found == set(writers)


if __name__ == "__main__":
    test_video_prompts()
