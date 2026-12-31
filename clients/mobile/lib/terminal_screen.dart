import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:xterm2/xterm.dart' as xterm;

import 'blue_hour.dart';
import 'factory_client.dart';
import 'read_components.dart';

void openTerminalWatch(
  BuildContext context, {
  required FactoryClient client,
  required Uri origin,
  required int teamId,
  required int slotId,
  required String? memberName,
  required VoidCallback onSignInRequired,
}) {
  pushTerminal(
    context,
    TerminalScreen(
      memberName: memberName ?? 'Team member #$slotId',
      connect: () =>
          client.watchTerminal(origin, teamId: teamId, slotId: slotId),
      onSignInRequired: onSignInRequired,
    ),
  );
}

// The full-screen terminal must not enter Flutter's transition snapshots.
void pushTerminal(BuildContext context, TerminalScreen screen) {
  Navigator.of(context, rootNavigator: true).push<void>(
    PageRouteBuilder<void>(
      allowSnapshotting: false,
      transitionDuration: Duration.zero,
      reverseTransitionDuration: Duration.zero,
      pageBuilder: (_, _, _) => screen,
    ),
  );
}

/// What a terminal that can also take input adds to this screen. The output
/// view itself stays read-only.
abstract class TerminalDesk extends ChangeNotifier {
  /// True when the pane is this phone's to type in.
  bool get typing;

  /// The controls under the terminal, or null for none.
  Widget? controls({required bool fullscreen});

  /// The user asked to show or hide the screen's controls: a notice was read.
  void dismiss() {}
}

class TerminalScreen extends StatefulWidget {
  const TerminalScreen({
    super.key,
    required this.memberName,
    required this.connect,
    required this.onSignInRequired,
    this.desk,
  });

  final TerminalDesk? desk;
  final String memberName;
  // Deliberately a stream, not a WebSocket: the view has no path back to a PTY.
  final Stream<TerminalWatchEvent> Function() connect;
  final VoidCallback onSignInRequired;

  @override
  State<TerminalScreen> createState() => _TerminalScreenState();
}

enum _Status {
  connecting('Connecting', Icons.hourglass_empty, ChipTone.quiet),
  live('Live', Icons.sensors, ChipTone.success),
  ended('Ended', Icons.stop_circle_outlined, ChipTone.quiet),
  signIn('Sign in needed', Icons.login, ChipTone.warning),
  forbidden('Not allowed', Icons.lock_outline, ChipTone.warning),
  failed('Failed', Icons.error_outline, ChipTone.warning);

  const _Status(this.label, this.icon, this.tone);
  final String label;
  final IconData icon;
  final ChipTone tone;
}

class _TerminalScreenState extends State<TerminalScreen>
    with WidgetsBindingObserver {
  static const _privacy = MethodChannel('synth_mobile/privacy');
  int _generation = 0;
  _Status _status = _Status.connecting;
  String? _message;
  String? _notice;
  bool _over = false; // Reconnect cannot help.
  _WatchTerminal? _terminal;
  StreamSubscription<TerminalWatchEvent>? _feed;
  ModalRoute<dynamic>? _route;
  bool _started = false;
  bool _protected = false;
  bool _hasWatched = false;
  bool _showLandscapeControls = false;
  int _zoomSteps = 0; // Zero shows every column; each step enlarges by 25%.
  final _pointerPolicy = xterm.TerminalController(
    pointerInputs: const xterm.PointerInputs.none(),
  );
  final _noFocus = FocusNode(canRequestFocus: false, skipTraversal: true);

  bool get _visible {
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    return (_route?.isCurrent ?? true) &&
        (lifecycle == null || lifecycle == AppLifecycleState.resumed);
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    widget.desk?.addListener(_deskChanged);
  }

  void _deskChanged() => setState(() {});

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _route = ModalRoute.of(context);
    if (MediaQuery.orientationOf(context) == Orientation.portrait) {
      _showLandscapeControls = false;
    }
    if (!_visible) {
      _interrupt();
    } else if (!_started) {
      unawaited(_start());
    }
    _started = true;
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    setState(() {
      if (state != AppLifecycleState.resumed) _interrupt();
    });
  }

  // reset (unlike clear) drops *both* buffers, including the current line,
  // scrollback, title stack and link table. Never reuse the stream parser.
  void _forgetTerminal() {
    final terminal = _terminal;
    if (terminal == null) return;
    _pointerPolicy.clearSelection();
    terminal.reset();
    terminal.dispose();
    _terminal = null;
  }

  void _stop() {
    _generation++;
    _feed?.cancel().ignore();
    _feed = null;
    _notice = null;
    _forgetTerminal();
  }

  void _interrupt() {
    _stop();
    _protected = false;
    if (_over || _status == _Status.forbidden || _status == _Status.signIn) {
      return;
    }
    _status = _Status.ended;
    _message = 'Terminal cleared. Reconnect to watch again.';
  }

  bool _current(int generation) =>
      mounted && _generation == generation && _visible;

  Future<void> _start() async {
    if (!_visible) return;
    _stop();
    final generation = _generation;
    setState(() {
      _status = _Status.connecting;
      _message = null;
      _showLandscapeControls = false;
      _protected = false;
    });

    bool secure;
    try {
      secure = await _privacy.invokeMethod<Object?>('protectTerminal') == true;
    } on PlatformException {
      secure = false;
    } on MissingPluginException {
      secure = false;
    }
    if (!_current(generation)) return;
    if (!secure) {
      setState(() {
        _status = _Status.failed;
        _message =
            'Screen protection is unavailable. The terminal was not opened.';
      });
      return;
    }
    setState(() => _protected = true);
    try {
      _feed = widget.connect().listen(
        (event) {
          if (!_current(generation)) return;
          switch (event) {
            case TerminalReconnecting():
              setState(() {
                _forgetTerminal();
                _notice = null;
                _status = _Status.connecting;
              });
            case TerminalNotice(:final message):
              setState(() => _notice = message);
            case TerminalStopped(:final message, :final refused):
              _feed?.cancel().ignore();
              _feed = null;
              setState(() {
                if (refused) _forgetTerminal();
                _notice = null;
                _over = true;
                _status = refused ? _Status.forbidden : _Status.ended;
                _message = message;
              });
            case TerminalConnected():
              setState(() {
                _terminal = _WatchTerminal();
                _hasWatched = true;
                _status = _Status.live;
              });
            case TerminalSize(:final cols, :final rows):
              setState(() => _terminal?.takePaneSize(cols, rows));
            case TerminalOutput(:final text):
              try {
                _terminal?.write(text);
              } on Object {
                _fail(generation, const FactoryReadException());
              }
          }
        },
        onError: (Object error) => _fail(generation, error),
        onDone: () {
          if (!_current(generation)) return;
          setState(() {
            _feed = null;
            _notice = null;
            _status = _Status.ended;
            _message = 'The terminal connection ended.';
          });
        },
        cancelOnError: true,
      );
    } on Object catch (error) {
      _fail(generation, error);
    }
  }

  void _fail(int generation, Object error) {
    if (!_current(generation)) return;
    _stop();
    setState(() {
      _status = switch (error) {
        SignInRequired() => _Status.signIn,
        ReadForbidden() => _Status.forbidden,
        _ => _Status.failed,
      };
      _message = switch (error) {
        SignInRequired() => null,
        ReadForbidden(:final code) => code == null ? null : 'Reason: $code',
        TerminalWatchUnavailable() => error.message,
        _ => 'Unable to watch this terminal.',
      };
    });
    if (error is SignInRequired) widget.onSignInRequired();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    widget.desk?.removeListener(_deskChanged);
    _stop();
    _noFocus.dispose();
    _pointerPolicy.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final terminal = _terminal;
    final typing = widget.desk?.typing ?? false;
    final canReconnect =
        !_over && (_status == _Status.ended || _status == _Status.failed);
    final landscape =
        MediaQuery.orientationOf(context) == Orientation.landscape;
    final landscapeLive = landscape && _status == _Status.live;
    final hideSystemBars = landscape && _hasWatched && !_showLandscapeControls;
    final fullscreen = landscapeLive && !_showLandscapeControls;
    void toggleControls() => setState(() {
      widget.desk?.dismiss();
      _showLandscapeControls = !_showLandscapeControls;
    });
    return Scaffold(
      appBar: fullscreen
          ? null
          : AppBar(
              title: Text(
                _protected ? widget.memberName : 'Watch terminal',
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
              ),
              actions: [
                if (landscapeLive)
                  IconButton(
                    tooltip: 'Hide terminal controls',
                    onPressed: toggleControls,
                    icon: const Icon(Icons.fullscreen),
                  ),
                if (_zoomSteps > 0)
                  IconButton(
                    tooltip: 'Fit terminal to width',
                    onPressed: () => setState(() => _zoomSteps = 0),
                    icon: const Icon(Icons.fit_screen),
                  ),
                IconButton(
                  tooltip: 'Decrease terminal text size',
                  onPressed: terminal != null && _zoomSteps > 0
                      ? () => setState(() => _zoomSteps--)
                      : null,
                  icon: const Icon(Icons.text_decrease),
                ),
                IconButton(
                  tooltip: 'Increase terminal text size',
                  onPressed: terminal != null && _zoomSteps < 8
                      ? () => setState(() => _zoomSteps++)
                      : null,
                  icon: const Icon(Icons.text_increase),
                ),
              ],
            ),
      body: SafeArea(
        top: fullscreen,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            if (hideSystemBars) const _ImmersiveBars(),
            if (!fullscreen)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 8),
                child: Wrap(
                  spacing: 8,
                  runSpacing: 4,
                  crossAxisAlignment: WrapCrossAlignment.center,
                  children: [
                    StatusChip(
                      label: typing ? 'Typing' : 'Read-only',
                      icon: typing
                          ? Icons.keyboard_outlined
                          : Icons.visibility_outlined,
                    ),
                    Semantics(
                      liveRegion: true,
                      child: StatusChip(
                        label: _status.label,
                        icon: _status.icon,
                        tone: _status.tone,
                      ),
                    ),
                    if (canReconnect)
                      TextButton.icon(
                        onPressed: _visible ? _start : null,
                        icon: const Icon(Icons.refresh),
                        label: const Text('Reconnect'),
                      ),
                  ],
                ),
              ),
            if (_notice case final notice?)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
                child: Semantics(liveRegion: true, child: Text(notice)),
              ),
            if (_message case final message?)
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
                child: Text(message),
              ),
            _OutputArea(
              // Only a feed that is open can take a request to type.
              controls: _feed == null
                  ? null
                  : widget.desk?.controls(fullscreen: fullscreen),
              child: terminal == null
                  ? ColoredBox(color: _paneTheme.background)
                  : Semantics(
                      label: 'Read-only terminal output',
                      hint: landscapeLive
                          ? (fullscreen
                                ? 'Show terminal controls'
                                : 'Hide terminal controls')
                          : null,
                      onTap: landscapeLive ? toggleControls : null,
                      excludeSemantics: true,
                      child: ExcludeFocus(
                        child: _WatchViewport(
                          zoom: 1 + _zoomSteps / 4,
                          view: xterm.TerminalView(
                            terminal,
                            key: ObjectKey(terminal),
                            theme: _paneTheme,
                            padding: const EdgeInsets.all(8),
                            textStyle: const xterm.TerminalStyle(fontSize: 14),
                            controller: _pointerPolicy,
                            focusNode: _noFocus,
                            autoResize: false,
                            readOnly: true,
                            hardwareKeyboardOnly: true,
                            simulateScroll: false,
                            shortcuts: const {},
                            onCopy: (_) async {},
                            onTapUp: landscapeLive
                                ? (_, _) => toggleControls()
                                : null,
                            onPaste: () async {},
                            onLongPressStart: (_, _) {},
                          ),
                        ),
                      ),
                    ),
            ),
          ],
        ),
      ),
    );
  }
}

/// The output, with the controls of a desk below it. The controls get at most
/// 60% of this space, so that they fit also above the phone's keyboard.
class _OutputArea extends StatelessWidget {
  const _OutputArea({required this.child, required this.controls});
  final Widget child;
  final Widget? controls;

  @override
  Widget build(BuildContext context) => Expanded(
    child: LayoutBuilder(
      builder: (context, box) => Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Expanded(child: child),
          if (controls case final controls?)
            ConstrainedBox(
              constraints: BoxConstraints(maxHeight: box.maxHeight * 0.6),
              child: controls,
            ),
        ],
      ),
    ),
  );
}

// Android's first-use immersive prompt can take focus. Clear the stream on
// focus loss, but leave the system prompt visible until the user dismisses it.
class _ImmersiveBars extends StatefulWidget {
  const _ImmersiveBars();

  @override
  State<_ImmersiveBars> createState() => _ImmersiveBarsState();
}

class _ImmersiveBarsState extends State<_ImmersiveBars> {
  static const _display = MethodChannel('synth_mobile/terminal_display');

  void _setFullscreen(bool enabled) {
    if (defaultTargetPlatform == TargetPlatform.android) {
      unawaited(_display.invokeMethod<void>('setFullscreen', enabled));
    }
  }

  @override
  void initState() {
    super.initState();
    _setFullscreen(true);
  }

  @override
  void dispose() {
    _setFullscreen(false);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => const SizedBox.shrink();
}

// This viewer sends no resize frames. The grid is 80×24, the size of the
// relay's unsized PTY, until the controller gives the size of the Supervisor's
// pane. Scale the rendered grid, never its row/column counts, when the phone or
// the reader changes zoom.
class _WatchViewport extends StatelessWidget {
  const _WatchViewport({required this.view, required this.zoom});
  final double zoom;
  final xterm.TerminalView view;

  @override
  Widget build(BuildContext context) {
    final cell = view.textStyle.measureCellSize(
      textScaler: MediaQuery.textScalerOf(context),
    );
    final padding = view.padding!;
    final width =
        (cell.width * view.terminal.viewWidth).ceilToDouble() +
        padding.horizontal;
    final height =
        (cell.height * view.terminal.viewHeight).ceilToDouble() +
        padding.vertical;
    return LayoutBuilder(
      builder: (context, box) {
        if (box.maxWidth <= 0 || box.maxHeight <= 0)
          return const SizedBox.shrink();
        final displayWidth = box.maxWidth * zoom;
        final scale = displayWidth / width;
        final displayHeight = math.max(box.maxHeight, height * scale);
        Widget canvas = SizedBox(
          width: displayWidth,
          height: displayHeight,
          child: FittedBox(
            fit: BoxFit.fill,
            child: SizedBox(
              width: width,
              height: displayHeight / scale,
              child: view,
            ),
          ),
        );
        if (displayHeight > box.maxHeight) {
          canvas = SingleChildScrollView(primary: false, child: canvas);
        }
        return SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          child: canvas,
        );
      },
    );
  }
}

class _WatchTerminal extends xterm.Terminal {
  _WatchTerminal()
    : super(
        maxLines: 1000,
        inputHandler: null,
        mouseHandler: null,
        // A new size never wraps a row that the pane did not wrap.
        reflowEnabled: false,
        // TerminalView otherwise installs an OS clipboard writer.
        onClipboardStore: (_, _) {},
        clipboardDecoder: (_, _) => null,
        allowITerm2ClipboardCapture: false,
        allowKittyClipboard: false,
      );

  // Ignore remote window operations (CSI 8 t). Neither terminal output nor
  // the phone's layout owns the relay geometry.
  @override
  void resize(int width, int height, [int? pixelWidth, int? pixelHeight]) {}

  /// Only the controller's size message changes the grid.
  void takePaneSize(int cols, int rows) => super.resize(cols, rows);

  // Display link text, not an actionable or retained OSC 8 URI.
  @override
  void setHyperlink(String params, String uri) {}
}

// ANSI applications generally assume a dark ground. Keep that contract even
// with light app chrome, using the existing Blue Hour night palette.
final _paneTheme = _blueHourTerminalTheme();

xterm.TerminalTheme _blueHourTerminalTheme() {
  final theme = blueHourTheme(Brightness.dark);
  final colors = theme.colorScheme;
  final roles = theme.extension<BlueHourRoles>()!;
  return xterm.TerminalTheme(
    cursor: colors.onSurface,
    selection: roles.accent,
    foreground: colors.onSurface,
    background: colors.surface,
    black: colors.surface,
    white: colors.onSurface,
    red: colors.error,
    green: roles.success,
    yellow: roles.warning,
    blue: colors.secondary,
    magenta: colors.primary,
    cyan: roles.success,
    brightBlack: colors.onSurfaceVariant,
    brightRed: colors.error,
    brightGreen: roles.success,
    brightYellow: roles.warning,
    brightBlue: colors.secondary,
    brightMagenta: colors.primary,
    brightCyan: roles.success,
    brightWhite: roles.onAccent,
    searchHitBackground: roles.warning,
    searchHitBackgroundCurrent: roles.success,
    searchHitForeground: colors.surface,
  );
}
