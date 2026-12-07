# Documentation Standards

This file is the constant instruction set for the documentation step. That step
runs before modernization. The agent reads the legacy project and writes
`README.md`, which explains what the code does. LMT shows that README to the user,
then passes it to the modernization agent as context.

## Rules

- Describe only what the code actually does. Every claim must come from code you
  have read or output you have seen. If something is unclear, say so under "Open
  questions" instead of guessing.
- Write for an engineer who has never seen this system. Use plain language and
  short paragraphs, and explain domain terms the first time they appear.
- Refer to code as `file.ext` or `file.ext:function`, so readers can find it.
- Do not propose the modernization itself. This README documents the system as it
  is today.

## Required sections of README.md, in this order

1. **Overview.** What the system is for, in three to five sentences. Include who
   would use it and what it produces.
2. **How to run it.** The exact command from `modernize.yaml`, and its inputs
   (arguments, stdin, files, environment variables) and outputs (stdout, files,
   exit codes).
3. **Input format.** The fields or structure the system expects. Include a short
   example taken from the test inputs.
4. **Output format.** What the output looks like. Include a short real example if
   you were able to run the system.
5. **Processing logic.** A step-by-step description of how input becomes output:
   the business rules, calculations, constants, rounding, ordering and validation.
   This is the most important section, so be precise.
6. **Error handling.** What happens with invalid, missing or empty input, and
   which exit code each case produces.
7. **Code structure.** A table of every source file with a one-line description of
   its role, and the main functions or classes in each.
8. **Dependencies and runtime.** The language and version it needs, plus any
   libraries, external systems, files or global state it relies on.
9. **Test inputs.** What each file in the test directory exercises.
10. **Known issues and risks.** Bugs, odd behaviour, dead code, hard-coded values
    and anything that would make modernization risky. Keep these out of the
    rewrite plan: modernization has to preserve observable behaviour.
11. **Open questions.** Anything you could not determine from the code.
