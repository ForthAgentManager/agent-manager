\ agent_context.f -- environment loaded before a generated candidate in the
\ fresh validator process.
\
\ It provides (1) the self-test assertion vocabulary and (2) the accumulated
\ skill library, so a candidate can call previously learned skills and prove
\ itself with assertions. The parent (agent.f) guarantees the skills tree and
\ manifest exist before any validator runs, so the includes below never abort.
\
\ If you load extra modules before agent.f in the parent session (e.g. foop or
\ space_invaders), mirror them here so the validator matches. The prompt always
\ walks the parent's live dictionary; this file gives the fresh validator the
\ corresponding implementation environment.

include agent_assert.f
include skills\manifest.f
