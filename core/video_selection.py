"""Creative choices for new drafts only. Never injected into evidence, checks or publishing."""

_SELECTION = (
    "Per-video creative selection v1. Optional treatments [For a misconception, show a counterexample then explain why. For a mystery, plant a visible clue then revisit its meaning. For scale, establish a familiar landmark then match framing across the change. For atmosphere, follow a quiet action then hold for its effect. When motion helps a spoken reveal, land the camera reveal on the key word then hold for clarity. When an object carries the story, show it clearly on the decisive beat then check that hands and captions leave the detail visible. When the outcome raises a useful question, show the verified result first then explain only supported causes without delaying warnings.] Keep all format, safety and approval rules. Story check v2. Where useful, show who cares and why, invite a fair guess, then answer it with evidence, a choice or a consequence. Let the answer cause the next question or stop. In longer work give each chapter a result that advances or complicates the central question and room to absorb it. Check that available material earns the runtime. Keep warnings and direct fixes immediate. Respect locked work and the required output. Compare two approaches for this specific video before drafting. "
    "Choose for the audience's starting knowledge, purpose, duration and available proof. Prefer comparable "
    "audience outcomes when supplied. Respect the series, language, evidence, length and format rules below. "
    "Use original wording. Reject unsupported stakes and filler. Keep this comparison internal. "
    "Return only the requested output. "
)

_SCRIPT = _SELECTION + (
    "Consider a visible mistake and correction, a hidden cause behind a familiar move, or a result followed "
    "by its demonstration. Other structures may fit better. Within the prescribed beats, make the opening "
    "promise clear, pace the build around available action or sound, renew interest only with new information "
    "and deliver the payoff. Check the result against the brief.\n\n"
)
_FOOTAGE = _SELECTION + (
    "Within the assigned task, weigh a visible action against its consequence or the turn in the dialogue. "
    "Use the strongest supported detail the clip can actually deliver. Preserve footage, audio and timing. "
    "Where little is known, stay literal. Do not invent a story or reveal.\n\n"
)
_CARD = _SELECTION + (
    "Compare leading with a surprising verified detail versus a familiar moment with a less obvious explanation. "
    "Keep the card tied to the scene and deliver the answer on the card. Preserve every qualification and source.\n\n"
)

_GENERIC = _SELECTION + (
    "Without a clip review, compare two ways to evoke the supplied game-level mood. "
    "Neither may claim a scene, action or outcome. Preserve the assigned angle.\n\n"
)

def __getattr__(name):
    if name in ("SCRIPT", "FOOTAGE", "CARD", "GENERIC"):
        from . import creative_guidance
        return creative_guidance.refresh(globals()["_" + name])
    raise AttributeError(name)

if not __package__:
    SCRIPT, FOOTAGE, CARD, GENERIC = _SCRIPT, _FOOTAGE, _CARD, _GENERIC
