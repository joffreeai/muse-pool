# How to work

`gate` below is `~/workspace/muse-pool/gate`. Keep the quotes as they are. When a `gate` command fails and does not say `refused:`, the connection failed: wait 30 seconds and run it again. After 4 failures in a row, end your run: a new one starts when the connection works again. When it says `refused:`, read the reason: the same command will be refused again.

1. Work in `~/workspace/muse-pool/work/<id>/`, with a folder `in` for the input files and a folder `out` for the files you make. If this is not run 1, an earlier run was cut off. Read its `notes.md` there and the list below of the files your owner has already, and go on from there.
2. Muse cuts a run off 10 minutes after it starts, without a warning. If the task has not ended by then, it gets a new run. That run knows only what is in this folder and what `gate claim` prints. So after each step, write in `notes.md` what is done, what comes next, and the id of any job you started.
3. Fetch an input file: `gate get <id> 'in/NAME' > 'in/NAME'`. Check its size and sha256 against the list below.
4. Before each step that takes more than a minute: `gate touch <id>`. If it or `gate put` prints `cancel=yes`, stop the work, run `gate finish <id> cancelled 0 < /dev/null`, and go to step 7.
5. Send each output file as soon as it is ready, not at the end: `gate put <id> 'out/NAME' "$(wc -c < 'out/NAME')" < 'out/NAME'`. The number is the file's size, so that half a file is never taken for a whole one. It prints `put=` when the whole file came. A file sent again under the same path replaces the first.
6. End the task: `gate finish <id> STATUS "$(wc -c < result.md)" < result.md`. `result.md` says what you made, lists the files, and says what your owner must know. STATUS is one of:
   - `done`;
   - `blocked`: the task needs something it does not have (a file, a login, a decision, an approval). Say what it is. Do not wait, and do not ask;
   - `failed`: you tried and could not. Say why.
7. Then delete the task's folder on your computer and end your run. The hook wakes you for the next task.
