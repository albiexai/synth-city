import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/terminal_screen.dart';
import 'package:xterm2/xterm.dart' as xterm;

const _privacy = MethodChannel('synth_mobile/privacy');
final _view = find.byType(xterm.TerminalView);

void _protect(WidgetTester tester, [Future<bool> Function()? confirm]) {
  final messenger = tester.binding.defaultBinaryMessenger;
  messenger.setMockMethodCallHandler(_privacy, (call) async {
    expect(call.method, 'protectTerminal');
    expect(call.arguments, isNull);
    return confirm == null ? true : await confirm();
  });
  addTearDown(() => messenger.setMockMethodCallHandler(_privacy, null));
}

class _Feeds {
  final attempts = <StreamController<TerminalWatchEvent>>[];
  int cancellations = 0;

  Stream<TerminalWatchEvent> connect() {
    final controller = StreamController<TerminalWatchEvent>(
      sync: true,
      onCancel: () {
        cancellations++;
      },
    );
    attempts.add(controller);
    return controller.stream;
  }

  void send(TerminalWatchEvent event) => attempts.last.add(event);
}

Future<void> _open(
  WidgetTester tester,
  Stream<TerminalWatchEvent> Function() connect, {
  VoidCallback? signIn,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(390, 844);
  addTearDown(tester.view.resetDevicePixelRatio);
  addTearDown(tester.view.resetPhysicalSize);
  await tester.pumpWidget(
    MaterialApp(
      theme: blueHourTheme(Brightness.light),
      home: TerminalScreen(
        memberName: 'Member One',
        connect: connect,
        onSignInRequired: signIn ?? () => fail('Unexpected sign-in request.'),
      ),
    ),
  );
  await tester.pump();
}

xterm.Terminal _model(WidgetTester tester) =>
    tester.widget<xterm.TerminalView>(_view).terminal;

void _state(String label, IconData icon) {
  expect(find.text(label), findsOneWidget);
  expect(find.byIcon(icon), findsOneWidget);
}

void main() {
  testWidgets('only a protected, connected feed can paint a terminal', (
    tester,
  ) async {
    final allowed = Completer<bool>();
    _protect(tester, () => allowed.future);
    final feeds = _Feeds();
    await _open(tester, feeds.connect);
    _state('Connecting', Icons.hourglass_empty);
    expect(find.text('Read-only'), findsOneWidget);
    expect(find.text('Member One'), findsNothing);
    expect(feeds.attempts, isEmpty);
    expect(_view, findsNothing);

    allowed.complete(true);
    await tester.pumpAndSettle();
    expect(feeds.attempts, hasLength(1));
    expect(find.text('Member One'), findsOneWidget);
    _state('Connecting', Icons.hourglass_empty);
    expect(_view, findsNothing);
    feeds.send(const TerminalConnected());
    feeds.send(const TerminalOutput('\x1b[32mfirst\x1b[0m'));
    await tester.pump();
    _state('Live', Icons.sensors);
    final first = _model(tester);
    expect(first.buffer.getText(), contains('first'));
    expect(find.text('Reconnect'), findsNothing);

    // Signal EOF; the observable completion here is the screen's Ended state,
    // not the controller's asynchronously delivered done future.
    unawaited(feeds.attempts.last.close());
    await tester.pump();
    _state('Ended', Icons.stop_circle_outlined);
    expect(_model(tester).buffer.getText(), contains('first'));
    await tester.pump(const Duration(minutes: 5));
    expect(feeds.attempts, hasLength(1));
    await tester.tap(find.text('Reconnect'));
    await tester.pump();
    _state('Connecting', Icons.hourglass_empty);
    expect(feeds.attempts, hasLength(2));
    expect(first.buffer.getText().trim(), isEmpty);
    expect(_view, findsNothing);
  });

  for (final throws in [false, true]) {
    testWidgets('protection ${throws ? 'error' : 'denial'} fails closed', (
      tester,
    ) async {
      var permitted = false;
      _protect(tester, () async {
        if (!permitted && throws) {
          throw PlatformException(code: 'private-detail');
        }
        return permitted;
      });
      final feeds = _Feeds();
      await _open(tester, feeds.connect);
      _state('Failed', Icons.error_outline);
      expect(feeds.attempts, isEmpty);
      expect(_view, findsNothing);
      expect(
        find.textContaining('Screen protection is unavailable'),
        findsOneWidget,
      );
      expect(find.textContaining('private-detail'), findsNothing);
      permitted = true;
      await tester.tap(find.text('Reconnect'));
      await tester.pump();
      expect(feeds.attempts, hasLength(1));
      _state('Connecting', Icons.hourglass_empty);
    });
  }

  testWidgets('network errors are safe; discovery sign-in goes to the app', (
    tester,
  ) async {
    _protect(tester);
    final feeds = _Feeds();
    var signIns = 0;
    await _open(tester, feeds.connect, signIn: () => signIns++);
    feeds.send(const TerminalConnected());
    feeds.send(const TerminalOutput('transient'));
    await tester.pump();
    final model = _model(tester);
    feeds.attempts.last.addError(StateError('private relay reason'));
    await tester.pump();
    _state('Failed', Icons.error_outline);
    expect(find.textContaining('private relay reason'), findsNothing);
    expect(find.text('Unable to watch this terminal.'), findsOneWidget);
    expect(model.buffer.getText().trim(), isEmpty);
    expect(_view, findsNothing);
    expect(signIns, 0);

    await tester.tap(find.text('Reconnect'));
    await tester.pump();
    const unavailable = TerminalWatchUnavailable();
    feeds.attempts.last.addError(unavailable);
    await tester.pump();
    expect(find.text(unavailable.message), findsOneWidget);
    expect(signIns, 0);
    await tester.tap(find.text('Reconnect'));
    await tester.pump();
    feeds.attempts.last.addError(const SignInRequired());
    await tester.pump();
    expect(signIns, 1);
    _state('Sign in needed', Icons.login);
    expect(find.text('Unable to watch this terminal.'), findsNothing);
    expect(find.text('Reconnect'), findsNothing);
  });

  for (final signIn in [true, false]) {
    final label = signIn ? 'Sign in needed' : 'Not allowed';
    final icon = signIn ? Icons.login : Icons.lock_outline;
    testWidgets('renewal clears live output and ends in $label', (
      tester,
    ) async {
      _protect(tester);
      final feeds = _Feeds();
      var signIns = 0;
      await _open(tester, feeds.connect, signIn: () => signIns++);
      feeds.send(const TerminalConnected());
      feeds.send(const TerminalOutput('private output'));
      await tester.pump();
      final model = _model(tester);
      feeds.send(const TerminalReconnecting());
      await tester.pump();
      _state('Connecting', Icons.hourglass_empty);
      expect(_view, findsNothing);
      expect(model.buffer.getText().trim(), isEmpty);
      feeds.attempts.last.addError(
        signIn ? const SignInRequired() : const ReadForbidden('admin_required'),
      );
      await tester.pump();
      _state(label, icon);
      expect(signIns, signIn ? 1 : 0);
      if (!signIn) expect(find.text('Reason: admin_required'), findsOneWidget);
      expect(find.text('Failed'), findsNothing);
      expect(find.text('Unable to watch this terminal.'), findsNothing);
      expect(find.text('Reconnect'), findsNothing);

      final lifecycle = tester.binding.handleAppLifecycleStateChanged;
      lifecycle(AppLifecycleState.inactive);
      lifecycle(AppLifecycleState.resumed);
      await tester.pump(const Duration(minutes: 5));
      _state(label, icon);
      expect(find.text('Reconnect'), findsNothing);
      expect(feeds.attempts, hasLength(1));
    });
  }

  testWidgets('background scrubs both buffers; only manual return reconnects', (
    tester,
  ) async {
    _protect(tester);
    final feeds = _Feeds();
    final lifecycle = tester.binding.handleAppLifecycleStateChanged;
    await _open(tester, feeds.connect);
    feeds.send(const TerminalConnected());
    feeds.send(const TerminalOutput('main-pane\x1b[?1049halt-pane'));
    await tester.pump();
    final old = _model(tester);
    expect(old.mainBuffer.getText(), contains('main-pane'));
    expect(old.altBuffer.getText(), contains('alt-pane'));
    lifecycle(AppLifecycleState.inactive);
    lifecycle(AppLifecycleState.paused);
    expect(feeds.cancellations, 1);
    expect(old.mainBuffer.getText().trim(), isEmpty);
    expect(old.altBuffer.getText().trim(), isEmpty);
    feeds.send(const TerminalOutput('stale'));
    lifecycle(AppLifecycleState.resumed);
    await tester.pump();
    _state('Ended', Icons.stop_circle_outlined);
    expect(_view, findsNothing);
    expect(feeds.attempts, hasLength(1));
    await tester.tap(find.text('Reconnect'));
    await tester.pump();
    feeds.send(const TerminalConnected());
    feeds.send(const TerminalOutput('new-pane'));
    await tester.pump();
    final fresh = _model(tester);
    expect(fresh.buffer.getText(), contains('new-pane'));
    expect(fresh.buffer.getText(), isNot(contains('stale')));
    await tester.pumpWidget(const SizedBox.shrink());
    expect(feeds.cancellations, 2);
    expect(fresh.buffer.getText().trim(), isEmpty);
  });

  testWidgets('leaving during protection cannot start a stale connection', (
    tester,
  ) async {
    final allowed = Completer<bool>();
    _protect(tester, () => allowed.future);
    final feeds = _Feeds();
    await _open(tester, feeds.connect);
    final lifecycle = tester.binding.handleAppLifecycleStateChanged;
    lifecycle(AppLifecycleState.inactive);
    lifecycle(AppLifecycleState.resumed);
    allowed.complete(true);
    await tester.pump();
    expect(feeds.attempts, isEmpty);
    _state('Ended', Icons.stop_circle_outlined);
    expect(_view, findsNothing);
  });

  testWidgets('full-width footer redraws never displace agent output', (
    tester,
  ) async {
    final nativeModes = <bool>[];
    const display = MethodChannel('synth_mobile/terminal_display');
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(display, (call) async {
      expect(call.method, 'setFullscreen');
      nativeModes.add(call.arguments as bool);
      return null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(display, null));
    _protect(tester);
    final feeds = _Feeds();
    await _open(tester, feeds.connect);
    feeds.send(const TerminalConnected());
    feeds.send(const TerminalOutput('\x1b[2J\x1b[1;1Hagent output'));
    await tester.pump();
    final model = _model(tester);

    Future<void> repaint(int tick) async {
      final footer = 'working $tick'.padRight(79, '-') + '|';
      feeds.send(TerminalOutput('\x1b[24;1H$footer\x1b[1;13H'));
      await tester.pump();
      expect(model.buffer.lines.length, 24);
      expect(model.buffer.lines[0].getText(), startsWith('agent output'));
      expect(model.buffer.lines[23].getText(), footer);
    }

    await repaint(1);
    await repaint(2);
    double paintedWidth() =>
        tester.getTopRight(_view).dx - tester.getTopLeft(_view).dx;
    expect(paintedWidth(), closeTo(390, 0.01));
    final left = tester.getTopLeft(_view).dx;
    await tester.dragFrom(const Offset(290, 350), const Offset(-160, 0));
    await tester.pumpAndSettle();
    expect(tester.getTopLeft(_view).dx, closeTo(left, 0.01));
    await repaint(3);
    await tester.tap(find.byTooltip('Increase terminal text size'));
    await tester.pump();
    await repaint(4);
    expect(paintedWidth(), greaterThan(390));
    await tester.dragFrom(const Offset(290, 350), const Offset(-160, 0));
    await tester.pumpAndSettle();
    expect(tester.getTopLeft(_view).dx, lessThan(left));
    await tester.tap(find.byTooltip('Fit terminal to width'));
    await tester.pumpAndSettle();
    expect(tester.getTopLeft(_view).dx, closeTo(left, 0.01));
    expect(paintedWidth(), closeTo(390, 0.01));
    tester.view.physicalSize = const Size(844, 390);
    await tester.pump();
    await repaint(5);
    expect(paintedWidth(), closeTo(844, 0.01));
    expect(find.byType(AppBar), findsNothing);
    expect(find.text('Read-only'), findsNothing);
    expect(nativeModes, [true]);
    await tester.tapAt(const Offset(100, 100));
    await tester.pumpAndSettle();
    expect(find.text('Live'), findsOneWidget);
    await tester.tap(find.byTooltip('Hide terminal controls'));
    await tester.pumpAndSettle();
    expect(find.byType(AppBar), findsNothing);
    tester.view.physicalSize = const Size(390, 844);
    await tester.pumpAndSettle();
    expect(find.text('Live'), findsOneWidget);
    expect(_model(tester), same(model));
    expect(feeds.attempts, hasLength(1));
    expect(nativeModes, [true, false, true, false]);
    tester.view.physicalSize = const Size(844, 390);
    await tester.pumpAndSettle();
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    await tester.pump();
    expect(_view, findsNothing);
    expect(nativeModes.last, isTrue);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    expect(find.text('Reconnect'), findsOneWidget);
    expect(feeds.attempts, hasLength(1));
    await tester.pumpWidget(const SizedBox.shrink());
    expect(nativeModes.last, isFalse);
  });

  testWidgets('scrollback is bounded, scrollable and local to this watch', (
    tester,
  ) async {
    _protect(tester);
    final feeds = _Feeds();
    await _open(tester, feeds.connect);
    feeds.send(const TerminalConnected());
    await tester.pump();
    final model = _model(tester);
    feeds.send(
      TerminalOutput('discarded\r\n${'line\r\n' * model.maxLines}recent'),
    );
    await tester.pump();
    expect(model.buffer.getText(), isNot(contains('discarded')));
    expect(model.buffer.getText(), contains('recent'));
    final state = tester.state<xterm.TerminalViewState>(_view);
    final position = state.scrollableState!.position;
    final bottom = position.pixels;
    await tester.drag(_view, const Offset(0, 150));
    await tester.pump();
    expect(position.pixels, lessThan(bottom));
  });

  testWidgets('escape sequences and copy/paste actions cannot access the OS', (
    tester,
  ) async {
    _protect(tester);
    final clipboardCalls = <String>[];
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method.startsWith('Clipboard.')) clipboardCalls.add(call.method);
      return null;
    });
    addTearDown(
      () => messenger.setMockMethodCallHandler(SystemChannels.platform, null),
    );
    final feeds = _Feeds();
    await _open(tester, feeds.connect);
    feeds.send(const TerminalConnected());
    await tester.pump();
    final model = _model(tester);
    final size = (model.viewWidth, model.viewHeight);
    feeds.send(
      const TerminalOutput(
        '\x1b]52;c;eA==\x07\x1b]52;c;?\x07'
        '\x1b]1337;CopyToClipboard=c\x07x\x1b]1337;EndCopy\x07'
        '\x1b]8;;https://example.invalid\x07link\x1b]8;;\x07'
        '\x1b[8;11;10t\x1b[6n',
      ),
    );
    await tester.pump();
    expect((model.viewWidth, model.viewHeight), size);
    expect(model.buffer.getText(), contains('link'));
    expect(model.hyperlinkAt(const xterm.CellOffset(1, 0)), isNull);
    final context = tester
        .state<xterm.TerminalViewState>(_view)
        .scrollableState!
        .context;
    Actions.invoke(
      context,
      const SelectAllTextIntent(SelectionChangedCause.keyboard),
    );
    Actions.invoke(context, CopySelectionTextIntent.copy);
    Actions.invoke(
      context,
      const PasteTextIntent(SelectionChangedCause.keyboard),
    );
    await tester.pump();
    expect(clipboardCalls, isEmpty);
    expect(find.byType(EditableText), findsNothing);
    expect(tester.testTextInput.isVisible, isFalse);
  });

  testWidgets('taps, keys, scrolling, zoom and reports send no socket frames', (
    tester,
  ) async {
    _protect(tester);
    final wire = (await tester.runAsync(_Wire.open))!;
    addTearDown(wire.close);
    await _open(tester, wire.connect);
    await tester.runAsync(
      () => wire.received.future.timeout(const Duration(seconds: 5)),
    );
    await tester.pumpAndSettle();
    _state('Live', Icons.sensors);
    expect(_model(tester).buffer.getText(), contains('wire-ready'));
    await tester.tap(_view);
    await tester.longPress(_view);
    await tester.sendKeyEvent(LogicalKeyboardKey.keyA);
    await tester.sendKeyEvent(LogicalKeyboardKey.enter);
    await tester.drag(_view, const Offset(0, -100));
    double paintedWidth() =>
        tester.getTopRight(_view).dx - tester.getTopLeft(_view).dx;
    final initial = paintedWidth();
    await tester.tap(find.byTooltip('Increase terminal text size'));
    await tester.pump();
    expect(paintedWidth(), greaterThan(initial));
    await tester.tap(find.byTooltip('Decrease terminal text size'));
    await tester.pump();
    expect(paintedWidth(), closeTo(initial, 0.01));
    expect(tester.testTextInput.isVisible, isFalse);
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.runAsync(
      () => wire.closed.future.timeout(const Duration(seconds: 5)),
    );
    expect(wire.clientFrames, 0);
  });
}

class _RealHttp extends HttpOverrides {}

// Only the loopback server and the production client run on a real I/O clock.
// A stream bridges their events into Flutter's deterministic frame clock.
class _Wire {
  _Wire(this.server, this.io);
  final HttpServer server;
  final Zone io;
  final client = FactoryClient();
  final closed = Completer<void>();
  final received = Completer<void>();
  int clientFrames = 0;

  static Future<_Wire> open() => HttpOverrides.runWithHttpOverrides(() async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final wire = _Wire(server, Zone.current);
    server.listen(wire.reply);
    return wire;
  }, _RealHttp());

  Future<void> reply(HttpRequest request) async {
    if (WebSocketTransformer.isUpgradeRequest(request)) {
      final socket = await WebSocketTransformer.upgrade(
        request,
        protocolSelector: (offers) => offers.single,
      );
      socket.listen((_) => clientFrames++, onDone: closed.complete);
      socket.add(
        utf8.encode('wire-ready\x1b[?1003h\x1b[?1004h\x1b[?2048h\x1b[6n'),
      );
    } else {
      request.response.headers.contentType = ContentType.json;
      request.response.write(
        jsonEncode(
          request.uri.path.endsWith('/sessions')
              ? {
                  'sessions': [
                    {
                      'team_preset_id': 1,
                      'team_slot_id': 2,
                      'status': 'active',
                      'pane_id': '%1',
                    },
                  ],
                }
              : {'token': 'fixture'},
        ),
      );
      await request.response.close();
    }
  }

  Stream<TerminalWatchEvent> connect() => Stream.multi((events) {
    final subscription = io.run(() {
      final origin = Uri.parse('http://127.0.0.1:${server.port}');
      return client
          .watchTerminal(origin, teamId: 1, slotId: 2)
          .listen(
            (event) {
              events.add(event);
              if (event is TerminalOutput && !received.isCompleted)
                received.complete();
            },
            onError: events.addError,
            onDone: events.close,
          );
    });
    events.onCancel = () => io.run(subscription.cancel);
  });

  Future<void> close() async {
    client.close();
    await server.close(force: true);
  }
}
