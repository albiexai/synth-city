// Command synth observes a Synth City controller and can attach to agent terminals.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"text/tabwriter"
	"time"

	tea "charm.land/bubbletea/v2"
	"golang.org/x/term"

	"synth.local/client/internal/factory"
	"synth.local/client/internal/tui"
)

var version = "dev" // Set at release time with -ldflags '-X main.version=…'.

const help = `synth — observe a Synth City controller

  synth [watch] [--team ID] [--category STATE] [--interval 5s]
  synth watch work ID [--interval 5s]
  synth work list [--team ID] [--category STATE | --attention] [--cursor TOKEN] [--json]
  synth work show ID [--json]
  synth sign in
  synth sign out

Sign in uses GitHub's device flow: open the address it prints and enter the code. On the factory's own
computer, with a localhost address, synth sign in also takes a one-time code. The session is kept in
$XDG_CONFIG_HOME/synth/sessions.json (default ~/.config/synth/sessions.json), for this controller only.
The operator token goes only to a v4.6 controller with sign-in off.
On the workboard, press I to sign in and O to sign out.

With saved factories, synth opens Factories unless you give --server.
Press F on the workboard to add, switch or remove factories. Watch requires a terminal.
Work list returns one page; pass its next cursor with the same filters to continue.
Work show and watch work take a Factory work item ID, not a GitHub issue number.
On the workboard, press / and enter a GitHub issue number to search across pages within your filters.
Press s on the workboard to cycle updated, status (attention first), and priority (1 first, unreported last).
Press S (Shift+s) to observe a team's Supervisor check-ins and last report. This read-only screen
requires your session, or SYNTH_CITY_OPERATOR_TOKEN with a v4.6 controller that has sign-in off,
and an HTTPS or loopback controller. Esc returns to your selection.
Press n on the workboard for Needs you. Enter opens the selected work item or agent list.
Press p for active campaign progress by team, or r in that view to refresh.
Press v to hide or show Observed Changes. Hidden changes are still recorded.
Press i on a work item to read its GitHub description, then c for comments.
Press o to open the issue in your browser, or y to copy its URL to your clipboard.
Press m to choose an agent's tmux pane. Enter watches read-only; Ctrl-] returns to the agent list.
The agent list shows observed activity; v previews the selected pane without attaching.
Agent settings labeled "At launch" describe that pane's launch; "Slot config" shows the current team
configuration. Neither confirms in-session changes. Unreported subscription plans are not inferred.
To type into the pane, press w instead of Enter. This needs your session, or SYNTH_CITY_OPERATOR_TOKEN
with a v4.6 controller that has sign-in off.
Interactive attachment requires HTTPS or a loopback connection such as an SSH tunnel.
Private issues use your local GitHub credentials, not the controller's Director key.

  --server URL   controller origin (default: http://127.0.0.1:8000)
  --server-name  machine name to show in watch (use for SSH-forwarded ports)
  --category     all, open, attention, review, active, queued, waiting, split, deferred, finished, unknown
  --json         original versioned Factory response on stdout; errors on stderr
  --version      print the TUI version and last known controller version offline
  --help         show this help

Workboard: ↑/↓ select · Enter details · d hide/recall · Esc back · a latest attention · c category
           i GitHub issue · t team · [/] page · Space freeze · r refresh · ? help · q quit (asks)
`

type options struct {
	server, serverName, cursor, category string
	team, id                             int64
	interval                             time.Duration
	command                              string
	json, version, help                  bool
	explicitServer                       bool
}

func parse(args []string) (options, error) {
	var o options
	var attention bool
	fs := flag.NewFlagSet("synth", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.StringVar(&o.server, "server", "http://127.0.0.1:8000", "controller origin")
	fs.StringVar(&o.serverName, "server-name", "", "controller name shown in watch")
	fs.Int64Var(&o.team, "team", 0, "team ID")
	fs.StringVar(&o.category, "category", "all", "work category")
	fs.BoolVar(&attention, "attention", false, "filter to attention")
	fs.StringVar(&o.cursor, "cursor", "", "page cursor")
	fs.DurationVar(&o.interval, "interval", 5*time.Second, "poll interval")
	fs.BoolVar(&o.json, "json", false, "output raw JSON")
	fs.BoolVar(&o.version, "version", false, "print version")
	fs.BoolVar(&o.help, "help", false, "show help")
	fs.BoolVar(&o.help, "h", false, "show help")
	// Let flags precede or follow a subcommand, e.g. --server URL work show ID --json.
	var words []string
	for len(args) > 0 {
		if err := fs.Parse(args); err != nil {
			return o, err
		}
		args = fs.Args()
		if len(args) > 0 {
			words = append(words, args[0])
			args = args[1:]
		}
	}
	if o.help || o.version {
		return o, nil
	}
	switch {
	case len(words) == 0, len(words) == 1 && words[0] == "watch":
		o.command = "watch"
	case len(words) == 2 && words[0] == "work" && words[1] == "list":
		o.command = "list"
	case len(words) == 2 && words[0] == "sign" && (words[1] == "in" || words[1] == "out"):
		o.command = "sign " + words[1]
	case len(words) == 3 && ((words[0] == "watch" && words[1] == "work") || (words[0] == "work" && words[1] == "show")):
		o.command = "show"
		if words[0] == "watch" {
			o.command = "follow"
		}
		id, err := strconv.ParseInt(words[2], 10, 64)
		if err != nil || id < 1 {
			return o, errors.New("work item ID must be a positive integer")
		}
		o.id = id
	default:
		return o, errors.New("unknown command or missing arguments; see synth --help")
	}
	filters := o.command == "watch" || o.command == "list"
	interactive := o.command == "watch" || o.command == "follow"
	var invalid error
	fs.Visit(func(f *flag.Flag) {
		switch f.Name {
		case "server":
			o.explicitServer = true
		case "team", "category", "attention":
			if !filters {
				invalid = fmt.Errorf("--%s is a list filter", f.Name)
			} else if f.Name == "team" && o.team < 1 {
				invalid = errors.New("--team must be a positive integer")
			}
		case "server-name":
			if !interactive {
				invalid = errors.New("--server-name requires watch")
			}
		case "json":
			if interactive || strings.HasPrefix(o.command, "sign ") {
				invalid = errors.New("--json requires work list or work show")
			}
		case "cursor":
			if o.command != "list" {
				invalid = errors.New("--cursor requires work list")
			}
		case "interval":
			if !interactive || o.interval < time.Second {
				invalid = errors.New("--interval requires watch and must be at least 1s")
			}
		}
	})
	if invalid != nil {
		return o, invalid
	}
	if attention {
		if o.category != "all" && o.category != "attention" {
			return o, errors.New("--attention conflicts with --category")
		}
		o.category = "attention"
	}
	if !factory.ValidCategoryFilter(o.category) {
		return o, fmt.Errorf("unknown category %q", o.category)
	}
	return o, nil
}

func run(ctx context.Context, args []string, out io.Writer) error {
	o, err := parse(args)
	if err != nil {
		return err
	}
	if o.help {
		_, err = io.WriteString(out, help)
		return err
	}
	c, err := factory.New(o.server)
	if err != nil {
		return err
	}
	if o.version {
		_, err = fmt.Fprintf(out, "synth %s\nController (last seen): %s\nController support: %s\n", version, c.LastVersion(), (factory.Versions{TUI: version}).Supported())
		return err
	}
	checkVersion := func(err error) error {
		if err == nil || errors.Is(err, factory.ErrSchema) {
			v := c.CheckVersions(ctx, version)
			if warning := v.Warning(); err != nil && warning != "" {
				return errors.New(warning)
			}
		}
		return err
	}
	q := factory.Query{Team: o.team, Category: o.category, Cursor: o.cursor}
	switch o.command {
	case "sign in":
		return signIn(ctx, c, out)
	case "sign out":
		if err := c.SignOut(ctx); err != nil {
			_, err = fmt.Fprintln(out, "Signed out here · the controller did not confirm")
			return err
		}
		_, err = fmt.Fprintln(out, "Signed out")
		return err
	case "watch", "follow":
		f, ok := out.(*os.File)
		if !ok || !term.IsTerminal(int(f.Fd())) || !term.IsTerminal(int(os.Stdin.Fd())) {
			return errors.New("watch needs an interactive terminal; use synth work list --json for a snapshot")
		}
		return tui.Watch(ctx, c, q, o.id, o.interval, o.serverName, version, o.explicitServer,
			tea.WithInput(os.Stdin), tea.WithOutput(out))
	case "list":
		page, err := c.List(ctx, q)
		if err = checkVersion(err); err != nil {
			return err
		}
		if o.json {
			_, err = fmt.Fprintf(out, "%s\n", page.Raw)
			return err
		}
		w := tabwriter.NewWriter(out, 0, 4, 2, ' ', 0)
		fmt.Fprintln(w, "WORK\tGITHUB\tSTATE\tTEAM\tTITLE")
		for _, item := range page.Items {
			ref := item.GitHubRef()
			if ref == "" {
				ref = "—"
			}
			fmt.Fprintf(w, "%d\t%s\t%s\t%s\t%s\n", item.ID, ref, item.Category, item.Team, item.Title)
		}
		if err := w.Flush(); err != nil {
			return err
		}
		_, err = fmt.Fprintf(out, "%d of %d work items\n", len(page.Items), page.Total)
		if err == nil && page.NextCursor != "" {
			_, err = fmt.Fprintln(out, "Next cursor:", factory.Plain(page.NextCursor))
		}
		return err
	default:
		d, err := c.Show(ctx, o.id)
		if err = checkVersion(err); err != nil {
			return err
		}
		if o.json {
			_, err = fmt.Fprintf(out, "%s\n", d.Raw)
			return err
		}
		i := d.Work
		if _, err = fmt.Fprintf(out, "#%d  %s\n%s · %s · %s\n", i.ID, i.Title, i.Category, i.Team, i.Repository); err != nil {
			return err
		}
		for _, f := range []struct{ label, value string }{{"GitHub", i.GitHubRef()}, {"Owner", i.Owner}, {"Waiting", i.Waiting}, {"Actor", i.Actor}, {"Session", i.Session}} {
			if strings.TrimSpace(f.value) != "" {
				if _, err := fmt.Fprintf(out, "%s: %s\n", f.label, f.value); err != nil {
					return err
				}
			}
		}
		return nil
	}
}

// Tests replace these to run at once.
var (
	now  = time.Now
	wait = func(ctx context.Context, d time.Duration) error {
		select {
		case <-time.After(d):
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
)

// Tests replace these: a local code is read from the terminal without echo.
var (
	isTerminal  = func() bool { return term.IsTerminal(int(os.Stdin.Fd())) }
	readHidden  = func() (string, error) { return readWithoutEcho(os.Stdin) }
	startReader = func(read func()) { go read() } // a test delays the start
)

// interrupts are what a person, or their terminal, sends to end the program.
var interrupts = []os.Signal{os.Interrupt, syscall.SIGTERM, syscall.SIGHUP, syscall.SIGQUIT}

// readWithoutEcho reads one line. An interrupt must not leave echo off, so only
// this function changes the terminal. Echo is off before the reader starts, and
// every way out restores it. A reader that starts late cannot undo that.
func readWithoutEcho(tty *os.File) (line string, err error) {
	ctx, stop := signal.NotifyContext(context.Background(), interrupts...)
	defer stop()
	fd := int(tty.Fd())
	state, err := term.MakeRaw(fd)
	if err != nil {
		return "", err
	}
	defer func() { err = errors.Join(err, term.Restore(fd, state)) }()
	type result struct {
		line string
		err  error
	}
	done := make(chan result, 1)
	startReader(func() {
		line, err := readTypedLine(tty)
		done <- result{line, err}
	})
	select {
	case r := <-done:
		return r.line, r.err
	case <-ctx.Done():
		return "", ctx.Err()
	}
}

// readTypedLine reads one line from a terminal in raw mode. It never changes the
// terminal, and the terminal does no line editing there.
func readTypedLine(r io.Reader) (string, error) {
	var line []byte
	var key [1]byte
	for {
		n, err := r.Read(key[:])
		if n == 0 {
			if err != nil {
				return "", err
			}
			continue
		}
		switch key[0] {
		case '\r', '\n':
			return string(line), nil
		case 0x03, 0x1c: // Ctrl+C and Ctrl+\ arrive as bytes, not signals
			return "", context.Canceled
		case 0x04: // Ctrl+D
			if len(line) == 0 {
				return "", io.EOF
			}
		case 0x15: // Ctrl+U
			line = line[:0]
		case '\b', 0x7f:
			line = line[:max(0, len(line)-1)]
		default:
			if key[0] >= ' ' {
				line = append(line, key[0])
			}
		}
	}
}

// signIn signs in with a local code, or runs the device flow in plain text. It
// prints the device code and the fixed GitHub address, never the session and
// never the local code.
func signIn(ctx context.Context, c *factory.Client, out io.Writer) error {
	o, err := c.SignInOptions(ctx)
	if err != nil {
		return err
	}
	if o.Local && isTerminal() {
		prompt := "Run synth-city sign-in on the factory's computer, then type the code."
		if o.Device {
			prompt += "\nOr press Enter alone to sign in with GitHub."
		}
		if _, err := fmt.Fprintf(out, "%s\nCode: ", prompt); err != nil {
			return err
		}
		code, err := readHidden()
		// Enter is not echoed, so end the prompt's line here.
		if _, printErr := fmt.Fprintln(out); printErr != nil {
			return printErr
		}
		if err != nil {
			return errors.New("could not read the code")
		}
		if strings.TrimSpace(code) != "" {
			// An interrupt from here on must not strand the new session: it
			// cancels ctx, and the client then signs the session out.
			ctx, stop := signal.NotifyContext(ctx, interrupts...)
			defer stop()
			session, err := c.RedeemLocalCode(ctx, o, code)
			if err != nil {
				return err
			}
			return finishSignIn(ctx, c, out, o.Instance, session)
		}
	}
	if !o.Device {
		return errors.New("sign in needs a local code, typed at a terminal")
	}
	ch, err := c.StartDevice(ctx, o)
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintf(out, "Open %s\nEnter the code %s\nWaiting for approval…\n", factory.DevicePage, ch.Code); err != nil {
		return err
	}
	deadline, interval, delay := now().Add(ch.ExpiresIn), ch.Interval, ch.Interval
	for {
		if err := wait(ctx, delay); err != nil {
			return err
		}
		if !now().Before(deadline) {
			return errors.New("the code expired; sign in again for a new code")
		}
		poll, err := c.PollSignIn(ctx, ch, interval)
		if err != nil {
			return err
		}
		switch poll.Kind {
		case factory.PollStopped:
			return errors.New(strings.ToLower(poll.Reason[:1]) + poll.Reason[1:])
		case factory.PollApproved:
			return finishSignIn(ctx, c, out, o.Instance, poll.Session)
		}
		interval, delay = poll.Interval, poll.Wait
	}
}

// finishSignIn is the one end of both ways: it checks the factory and saves.
func finishSignIn(ctx context.Context, c *factory.Client, out io.Writer, instance string, s factory.NewSession) error {
	id, err := c.FinishSignIn(ctx, instance, s)
	if err != nil {
		return err
	}
	_, err = fmt.Fprintf(out, "Signed in as %s (%s)\n", id.Name, id.Role)
	return err
}

func main() {
	if err := run(context.Background(), os.Args[1:], os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "synth:", factory.Plain(err.Error()))
		os.Exit(1)
	}
}
