-- The Crate — one-click macOS launcher app (source).
--
-- Double-click behaviour of the built app:
--   * not running  -> starts Docker Desktop (if needed), the database and the API
--                     in the background and opens the browser. No Terminal window.
--   * already running -> dialog: Stop server / Open browser / Cancel.
-- Server output goes to /tmp/thecrate.log.
--
-- BEFORE BUILDING, edit the two lines marked EDIT below:
--   repoRoot — absolute path of YOUR clone of this repository.
--   apiPort  — any free local port (default 8020 so it never fights other
--              dev stacks that commonly sit on 8000).
--
-- BUILD the app, either way:
--   A) Terminal (no Automator involved):
--        osacompile -o "$HOME/Desktop/The Crate.app" scripts/open_thecrate.applescript
--   B) Automator: File > New > "Application", add a "Run AppleScript" action and
--      paste ONLY the body of the run handler below (the lines between `on run`
--      and `end run`) inside Automator's own `on run {input, parameters}` ...
--      `return input` template. Keep Automator's template lines; pasting a second
--      `on run` handler makes Automator fail with error -212.
--
-- Custom icon: copy an image, right-click the app > Get Info, click the small
-- icon at the top-left, paste (Cmd+V).
-- Full walkthrough: SETUP.md > "Optional — one-click launcher app (macOS)".

on run
	set repoRoot to "/Users/5_prcntr/Documents/github/the-crate" -- EDIT: absolute path of your clone
	set apiPort to "8020" -- EDIT if this port is taken on your machine

	set startScript to repoRoot & "/scripts/start_app.sh"
	set stopScript to repoRoot & "/scripts/stop_app.sh"
	set cratesURL to "http://127.0.0.1:" & apiPort & "/crates"

	-- is OUR api already running? (health payload check, not just any listener)
	try
		do shell script "curl -s --max-time 2 http://127.0.0.1:" & apiPort & "/health | grep -q pipeline_level"
		set isRunning to true
	on error
		set isRunning to false
	end try

	if isRunning then
		set answer to button returned of (display dialog "The Crate is already running." buttons {"Stop server", "Open browser", "Cancel"} default button "Open browser" giving up after 60)
		if answer is "Stop server" then
			do shell script quoted form of stopScript
		else if answer is "Open browser" then
			do shell script "open " & cratesURL
		end if
	else
		-- detached launch: survives this app quitting; port travels as $1
		do shell script quoted form of startScript & " " & apiPort & " > /tmp/thecrate.log 2>&1 &"
	end if
end run
