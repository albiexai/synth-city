import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/supervisor_actions.dart';
import 'package:synth_mobile/supervisor_card.dart';
import 'package:synth_mobile/supervisor_keys.dart';
import 'package:synth_mobile/supervisor_screen.dart';
import 'package:synth_mobile/terminal_screen.dart';
import 'package:xterm2/xterm.dart' as xterm;

import 'golden_fonts.dart';

const _privacy = MethodChannel('synth_mobile/privacy');
const _display = MethodChannel('synth_mobile/terminal_display');
final _view = find.byType(xterm.TerminalView);
const _pipeClosed = SupervisorNotice(
  SupervisorNoticeKind.outputUnavailable,
  detail: 'pipe_closed',
);
const _unavailable = 'Output is unavailable. The output pipe closed.';

class _Feeds {
  final open = <StreamController<SupervisorTerminalEvent>>[];
  int cancelled = 0;

  Stream<SupervisorTerminalEvent> call() {
    final feed = StreamController<SupervisorTerminalEvent>(
      sync: true,
      onCancel: () {
        cancelled++;
      },
    );
    open.add(feed);
    return feed.stream;
  }

  // The real watch closes its stream after an end or an error.
  void send(SupervisorTerminalEvent event) {
    open.last.add(event);
    if (event is SupervisorEnded) unawaited(open.last.close());
  }

  void fail(Object error) {
    open.last.addError(error);
    unawaited(open.last.close());
  }
}

Future<_Feeds> _watch(
  WidgetTester tester, {
  VoidCallback? signIn,
  Brightness mode = Brightness.light,
  _Feeds? feeds,
  TerminalDesk? desk,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(390, 844);
  addTearDown(tester.view.reset);
  final messenger = tester.binding.defaultBinaryMessenger;
  messenger.setMockMethodCallHandler(_privacy, (_) async => true);
  addTearDown(() => messenger.setMockMethodCallHandler(_privacy, null));
  // In landscape the screen asks Android to hide its bars.
  messenger.setMockMethodCallHandler(_display, (_) async => null);
  addTearDown(() => messenger.setMockMethodCallHandler(_display, null));
  final watched = feeds ?? _Feeds();
  await tester.pumpWidget(
    MaterialApp(
      debugShowCheckedModeBanner: false,
      theme: blueHourTheme(mode),
      home: TerminalScreen(
        memberName: 'Supervisor',
        connect: () =>
            keepWatching(watched.call, desk is SupervisorDesk ? desk : null),
        desk: desk,
        onSignInRequired: signIn ?? () => fail('Unexpected sign-in request.'),
      ),
    ),
  );
  await tester.pumpAndSettle();
  return watched;
}

Future<void> _send(
  WidgetTester tester,
  _Feeds feeds,
  List<SupervisorTerminalEvent> events,
) async {
  events.forEach(feeds.send);
  await tester.pump();
  await tester.pump();
}

const _attached = SupervisorAttached();
const _output = SupervisorOutput('supervisor output');
const _dropped = SupervisorEnded(1001, 'disconnect');

String _text(WidgetTester tester) =>
    tester.widget<xterm.TerminalView>(_view).terminal.buffer.getText();

xterm.Terminal _model(WidgetTester tester) =>
    tester.widget<xterm.TerminalView>(_view).terminal;

/// A pane as the controller sends it: its size, then a cleared screen with a
/// full-width rule and the cursor after the prompt on the line above the last.
List<SupervisorTerminalEvent> _pane(int cols, int rows) => [
  SupervisorSize(cols, rows),
  SupervisorOutput(
    '\x1b[0m\x1b[H\x1b[2J${'=' * cols}\x1b[${rows - 1};1H> \x1b[${rows - 1};3H',
  ),
];

/// The cursor's whole row is inside the terminal's box.
void _expectCursorInView(WidgetTester tester) {
  final terminal = tester.state<xterm.TerminalViewState>(_view).renderTerminal;
  final box = tester.getRect(_view);
  final top = terminal.localToGlobal(terminal.cursorOffset).dy;
  final bottom = terminal
      .localToGlobal(
        terminal.cursorOffset + Offset(0, terminal.cursorSize.height),
      )
      .dy;
  expect(top, greaterThanOrEqualTo(box.top - 0.5));
  expect(bottom, lessThanOrEqualTo(box.bottom + 0.5));
}

/// The first and the last row of the buffer that the box shows.
(int, int) _rowsInView(WidgetTester tester) {
  final terminal = tester.state<xterm.TerminalViewState>(_view).renderTerminal;
  final box = tester.getRect(_view);
  int row(Offset at) => terminal.getCellOffset(terminal.globalToLocal(at)).y;
  return (
    row(box.topLeft + const Offset(1, 12)),
    row(box.bottomLeft + const Offset(1, -12)),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(loadSdkFonts);

  testWidgets('shows output unavailable without closing', (tester) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached, _output, _pipeClosed]);

    expect(find.text(_unavailable), findsOneWidget);
    expect(find.text('Live'), findsOneWidget);
    expect(_text(tester), contains('supervisor output'));
    expect(feeds.cancelled, 0);
  });

  testWidgets('clears it when output returns', (tester) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached, _pipeClosed]);
    await _send(tester, feeds, const [
      SupervisorNotice(SupervisorNoticeKind.outputAvailable),
    ]);

    expect(find.text(_unavailable), findsNothing);
    expect(find.text('Live'), findsOneWidget);
  });

  for (final (kind, detail, shown) in [
    (
      SupervisorNoticeKind.outputUnavailable,
      'stream_folder_refused',
      'Output is unavailable. The controller refused its stream folder.',
    ),
    (SupervisorNoticeKind.outputUnavailable, null, 'Output is unavailable.'),
    (SupervisorNoticeKind.paneBusy, null, 'The pane is in copy mode.'),
    (SupervisorNoticeKind.writerBusy, 'a paste', 'Another writer is typing.'),
    (SupervisorNoticeKind.writerLost, null, 'Someone else took over typing.'),
    (SupervisorNoticeKind.inputLimited, null, 'Input is limited.'),
  ]) {
    testWidgets('${kind.name} ${detail ?? ''} has app text', (tester) async {
      final feeds = await _watch(tester);
      await _send(tester, feeds, [
        _attached,
        SupervisorNotice(kind, detail: detail),
      ]);
      // A mode frame says nothing and must not clear the notice.
      await _send(tester, feeds, const [
        SupervisorNotice(SupervisorNoticeKind.mode),
      ]);

      expect(find.text(shown), findsOneWidget);
    });
  }

  testWidgets('stops reconnecting when access ends', (tester) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [
      _attached,
      _output,
      _pipeClosed,
      const SupervisorEnded(4401, 'access_ended'),
    ]);

    expect(find.text('Your access to this terminal ended.'), findsOneWidget);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text(_unavailable), findsNothing);
    expect(find.text('Reconnect'), findsNothing);
    expect(_view, findsNothing);
    await tester.pump(const Duration(minutes: 5));
    expect(feeds.open, hasLength(1));
  });

  for (final (code, message) in [
    (4404, 'The Supervisor terminal has ended.'),
    (4403, 'The controller refused this connection.'),
  ]) {
    testWidgets('close code $code stops for good', (tester) async {
      final feeds = await _watch(tester);
      await _send(tester, feeds, [_attached, _output]);
      expect(_text(tester), contains('supervisor output'));
      await _send(tester, feeds, [SupervisorEnded(code, '')]);
      // A gone pane keeps the last screen. A refusal clears it.
      expect(_view, code == 4403 ? findsNothing : findsOneWidget);
      for (final state in [
        AppLifecycleState.inactive,
        AppLifecycleState.resumed,
      ]) {
        tester.binding.handleAppLifecycleStateChanged(state);
        await tester.pump();
      }

      expect(find.text(message), findsOneWidget);
      expect(find.text('Reconnect'), findsNothing);
      await tester.pump(const Duration(minutes: 5));
      expect(feeds.open, hasLength(1));
    });
  }

  testWidgets('waits 1, 2, 5, 10 and 30 seconds, then offers Reconnect', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    var attempts = 1;
    for (final seconds in [1, 2, 5, 10, 30]) {
      // An attach that drops at once does not start the delays again.
      await _send(tester, feeds, [_attached, _output, _pipeClosed]);
      expect(find.text(_unavailable), findsOneWidget);
      await _send(tester, feeds, [_dropped]);
      expect(find.text('Connecting'), findsOneWidget);
      expect(find.text(_unavailable), findsNothing);
      expect(_view, findsNothing);
      await tester.pump(Duration(milliseconds: seconds * 1000 - 100));
      expect(feeds.open, hasLength(attempts));
      await tester.pump(const Duration(milliseconds: 100));
      expect(feeds.open, hasLength(++attempts));
    }
    await _send(tester, feeds, [_attached, _output, _pipeClosed, _dropped]);

    expect(find.text('Ended'), findsOneWidget);
    expect(find.text(_unavailable), findsNothing);
    await tester.pump(const Duration(minutes: 5));
    expect(feeds.open, hasLength(6));
    await tester.tap(find.text('Reconnect'));
    await tester.pumpAndSettle();
    expect(feeds.open, hasLength(7));
  });

  testWidgets('a watch that goes silent after each snapshot gives up', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    // The time alone does not show that a connection stayed up.
    for (final seconds in [1, 2, 5, 10, 30]) {
      await _send(tester, feeds, [_attached, _output]);
      await tester.pump(const Duration(seconds: 90));
      feeds.fail(const FactoryReadException());
      await tester.pump();
      await tester.pump(Duration(seconds: seconds));
    }
    await _send(tester, feeds, [_attached, _output]);
    await tester.pump(const Duration(seconds: 90));
    feeds.fail(const FactoryReadException());
    await tester.pump();
    await tester.pump(const Duration(minutes: 5));

    expect(feeds.open, hasLength(6));
    expect(find.text('Reconnect'), findsOneWidget);
  });

  testWidgets('the delays start again after a connection that stayed up', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_dropped]);
    await tester.pump(const Duration(seconds: 1));
    await _send(tester, feeds, [_attached, const SupervisorStayedUp()]);
    await _send(tester, feeds, [_dropped]);
    await tester.pump(const Duration(seconds: 1));

    expect(feeds.open, hasLength(3));
  });

  for (final error in <FactoryReadException>[
    const FactoryReadException(),
    FactoryRateLimited(DateTime.utc(2026, 12, 24)),
  ]) {
    testWidgets('${error.runtimeType} is tried again', (tester) async {
      final feeds = await _watch(tester);
      feeds.fail(error);
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));

      expect(feeds.open, hasLength(2));
    });
  }

  for (final (moment, events) in [
    ('while live', [_attached, _output]),
    ('while it waits', [_attached, _output, _dropped]),
  ]) {
    testWidgets('background $moment leaves a manual Reconnect', (tester) async {
      final feeds = await _watch(tester);
      await _send(tester, feeds, events);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await tester.pump(const Duration(minutes: 5));
      expect(feeds.open, hasLength(1));
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pump(const Duration(minutes: 5));
      expect(feeds.open, hasLength(1));
      expect(_view, findsNothing);
      await tester.tap(find.text('Reconnect'));
      await tester.pumpAndSettle();
      expect(feeds.open, hasLength(2));
    });
  }

  for (final (error, message) in <(FactoryReadException, String)>[
    (
      const ReadForbidden('supervisor_terminal_not_allowed'),
      'You can no longer watch this Supervisor.',
    ),
    (
      const SupervisorNeedsSignIn(),
      'Turn on sign-in on the controller. Then sign in on this phone.',
    ),
  ]) {
    testWidgets('${error.runtimeType} is not tried again', (tester) async {
      final feeds = await _watch(tester);
      feeds.fail(error);
      await tester.pump();
      await tester.pump(const Duration(minutes: 5));

      expect(find.text(message), findsOneWidget);
      expect(find.text('Reconnect'), findsNothing);
      expect(feeds.open, hasLength(1));
    });
  }

  testWidgets('a 401 goes to the app', (tester) async {
    var asked = 0;
    final feeds = await _watch(tester, signIn: () => asked++);
    feeds.fail(const SignInRequired());
    await tester.pump();
    await tester.pump(const Duration(minutes: 5));

    expect(asked, 1);
    expect(feeds.open, hasLength(1));
  });

  testWidgets('a stream that ends without an event is not a reconnect', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached]);
    unawaited(feeds.open.last.close());
    await tester.pump();
    await tester.pump();

    expect(find.text('The watch stopped.'), findsOneWidget);
    expect(find.text('Ended'), findsOneWidget);
    await tester.pump(const Duration(minutes: 5));
    expect(feeds.open, hasLength(1));
  });

  testWidgets('leaving cancels the watch and a pending reconnect', (
    tester,
  ) async {
    final live = _Feeds();
    final watch = keepWatching(live.call).listen((_) {});
    unawaited(watch.cancel());
    await tester.pump();
    expect(live.cancelled, 1);

    final waiting = _Feeds();
    final retry = keepWatching(waiting.call).listen((_) {});
    await tester.pump();
    waiting.send(_dropped);
    unawaited(retry.cancel());
    await tester.pump(const Duration(minutes: 5));
    expect(waiting.open, hasLength(1));
  });

  for (final window in const [Size(390, 844), Size(1280, 800)]) {
    testWidgets('typed text stands on the input line, ${window.width} wide', (
      tester,
    ) async {
      final feeds = await _watch(tester);
      tester.view.physicalSize = window;
      await _send(tester, feeds, [_attached]);
      for (final (cols, rows) in const [(80, 24), (132, 43), (60, 20)]) {
        await _send(tester, feeds, [
          ..._pane(cols, rows),
          const SupervisorOutput('typed'),
        ]);
        final model = _model(tester);
        String line(int row) =>
            model.buffer.lines[model.buffer.scrollBack + row].getText();
        expect((model.viewWidth, model.viewHeight), (cols, rows));
        expect(line(rows - 2), '> typed');
        // The pane's widest row stays one row, inside the window.
        expect(line(0), '=' * cols);
        expect(line(1), isEmpty);
        expect(
          tester.getTopRight(_view).dx - tester.getTopLeft(_view).dx,
          closeTo(window.width, 0.01),
        );
      }
    });
  }

  testWidgets('keeps 80 by 24 without a size, and wraps no earlier row', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached, _output]);
    final first = _model(tester);
    expect((first.viewWidth, first.viewHeight), (80, 24));

    final row = 'a' * 100;
    await _send(tester, feeds, [
      const SupervisorSize(100, 5),
      SupervisorOutput('\x1b[H\x1b[2J$row${'\r\n' * 8}'),
    ]);
    final lines = first.buffer.lines.length;
    await _send(tester, feeds, [const SupervisorSize(40, 5)]);
    expect(first.buffer.lines.length, lines);

    // A new connection has no size until the controller sends one.
    await _send(tester, feeds, [_dropped]);
    await tester.pump(const Duration(seconds: 1));
    await _send(tester, feeds, [_attached]);
    final next = _model(tester);
    expect((next.viewWidth, next.viewHeight), (80, 24));
  });

  _controlTests();
  _typingTests();
  _actionTests();

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('watch screen golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final feeds = await _watch(tester, mode: mode);
        await _send(tester, feeds, [_attached, _output, _pipeClosed]);
        await tester.pumpAndSettle();

        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/watch_${mode.name}$suffix.png'),
        );
      });
    }
  }

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('wide pane golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final feeds = await _watch(tester, mode: mode);
        await _send(tester, feeds, [
          _attached,
          ..._pane(120, 36),
          const SupervisorOutput('typed text on the input line'),
        ]);
        await tester.pumpAndSettle();

        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/supervisor_pane_${mode.name}$suffix.png'),
        );
      });
    }
  }

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('control offer golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.view.devicePixelRatio = 1;
        tester.view.physicalSize = const Size(390, 420);
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.view.reset);
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        var asked = 0;
        await tester.pumpWidget(
          MaterialApp(
            debugShowCheckedModeBanner: false,
            theme: blueHourTheme(mode),
            home: PhoneControl(
              allowed: false,
              signInAgain: () => asked++,
              child: const Scaffold(
                body: SingleChildScrollView(
                  padding: EdgeInsets.all(20),
                  child: SupervisorCard(
                    look: (session: null, failure: null),
                    onWatch: _unused,
                  ),
                ),
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();
        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/control_offer_${mode.name}$suffix.png'),
        );
        await tester.tap(find.text('Sign in again to control it'));
        expect(asked, 1);
      });
    }
  }
}

void _unused(SupervisorSession session) {}

/// The controls alone. Returns what they send.
Future<List<List<int>>> _controls(
  WidgetTester tester, [
  List<String>? notes,
]) async {
  final sent = <List<int>>[];
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(
        body: SupervisorControls(
          onSend: (bytes) {
            sent.add(bytes);
            return true;
          },
          onNote: notes?.add,
        ),
      ),
    ),
  );
  return sent;
}

final class _Desk extends TerminalDesk {
  @override
  bool typing = false;

  void grant() {
    typing = true;
    notifyListeners();
  }

  @override
  Widget? controls({required bool fullscreen}) =>
      SupervisorControls(onSend: typing ? (_) => true : null);
}

final _field = find.byType(TextField);
Future<void> _tap(WidgetTester tester, Finder target) async {
  await tester.ensureVisible(target);
  await tester.pump();
  await tester.tap(target);
  await tester.pump();
  await tester.pump();
}

void _controlTests() {
  testWidgets('sends text without control characters, and each key', (
    tester,
  ) async {
    final sent = await _controls(tester);
    await _tap(tester, find.text('Type'));
    expect(sent, isEmpty);

    await tester.enterText(_field, 'ls\t-a');
    await _tap(tester, find.text('Type'));
    expect(sent, [typedBytes('ls-a')]);
    expect(tester.widget<TextField>(_field).controller!.text, isEmpty);

    await tester.enterText(_field, 'pwd');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pump();
    for (final key in SupervisorKey.values.reversed) {
      await _tap(tester, find.text(key.label));
    }
    expect(sent.skip(1), [
      typedBytes('pwd'),
      for (final key in SupervisorKey.values.reversed) key.bytes,
    ]);
  });

  testWidgets('one frame presses Enter, only after the whole text', (
    tester,
  ) async {
    final notes = <String>[];
    final sent = await _controls(tester, notes);
    final enter = find.text('Type and press Enter');

    await _tap(tester, enter);
    expect(sent, isEmpty);
    await tester.enterText(_field, 'ls -a é 🎉');
    await _tap(tester, enter);
    expect(sent.single, [...typedBytes('ls -a é 🎉'), 0x0d]);
    expect(notes, isEmpty);

    // A control, a no-break space, a joined emoji and a very new one.
    for (final text in ['a\tb', 'a\u00a0b', '👨\u200d👩', 'a \u{1FA77}']) {
      await tester.enterText(_field, text);
      await _tap(tester, enter);
      expect(sent.last, typedBytes(text), reason: text);
    }
    expect(notes, hasLength(4));
    expect(notes.first, startsWith('Typed without Enter.'));
  });

  testWidgets('the text field learns and keeps nothing', (tester) async {
    await _controls(tester);

    final field = tester.widget<TextField>(_field);
    expect(field.autocorrect, isFalse);
    expect(field.enableSuggestions, isFalse);
    expect(field.enableIMEPersonalizedLearning, isFalse);
    expect(field.restorationId, isNull);
    expect(field.autofillHints, isNull);
  });

  testWidgets('waits after Esc before the next send', (tester) async {
    final sent = await _controls(tester);

    await _tap(tester, find.text('Esc'));
    await tester.enterText(_field, 'q');
    await _tap(tester, find.text('Enter'));
    await _tap(tester, find.text('Type'));
    await tester.testTextInput.receiveAction(TextInputAction.send);
    expect(sent, [SupervisorKey.escape.bytes]);
    await tester.pump(const Duration(milliseconds: 150));
    await _tap(tester, find.text('Enter'));
    expect(sent.last, SupervisorKey.enter.bytes);
    // Controls that go away during the wait leave no timer behind.
    await _tap(tester, find.text('Esc'));
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('the screen shows what its desk offers', (tester) async {
    final desk = _Desk();
    final feeds = await _watch(tester, desk: desk);
    await _send(tester, feeds, [_attached, _output]);
    expect(find.text('Read-only'), findsOneWidget);
    expect(_field, findsNothing);

    desk.grant();
    await tester.pump();

    expect(find.text('Typing'), findsOneWidget);
    expect(find.text('Read-only'), findsNothing);
    expect(_field, findsOneWidget);
  });
}

/// A watching screen that can type, with a stand-in for the Type connection.
class _Typing {
  final watch = _Feeds();
  final type = _Feeds();
  final sent = <List<int>>[];
  final cancelledWatches = <int>[];
  bool accepts = true;
  int signIns = 0;
  late final desk = SupervisorDesk(() {
    cancelledWatches.add(watch.cancelled);
    return (
      events: type.call(),
      send: (bytes) {
        sent.add(bytes);
        return accepts;
      },
    );
  }, signInAgain: () => signIns++);

  Future<void> open(
    WidgetTester tester, {
    Brightness mode = Brightness.light,
    VoidCallback? signIn,
  }) async {
    await _watch(tester, feeds: watch, desk: desk, mode: mode, signIn: signIn);
    await _send(tester, watch, [_attached, _output]);
  }

  Future<void> start(WidgetTester tester) async {
    await tester.tap(find.text('Type'));
    await tester.pump();
    await _send(tester, type, [_attached, _output]);
  }

  Future<void> grant(WidgetTester tester) async {
    await start(tester);
    await _send(tester, type, [const SupervisorGranted()]);
  }
}

void _typingTests() {
  testWidgets('type closes the watch first and asks for the pane', (
    tester,
  ) async {
    final screen = _Typing();
    await screen.open(tester);
    expect(find.text('Read-only'), findsOneWidget);

    await screen.start(tester);

    expect(screen.cancelledWatches, [1]);
    expect(find.text('Asking for the pane.'), findsOneWidget);
    expect(_field, findsNothing);
    expect(find.text('Esc'), findsNothing);

    await _send(tester, screen.type, [const SupervisorGranted()]);
    expect(find.text('Typing'), findsOneWidget);
    await _tap(tester, find.text('Enter'));
    expect(screen.sent, [SupervisorKey.enter.bytes]);

    // The typing connection gets the pane size too.
    await _send(tester, screen.type, _pane(100, 30));
    final model = _model(tester);
    expect((model.viewWidth, model.viewHeight), (100, 30));
  });

  testWidgets('a notice about output keeps the unsent text', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);
    await tester.enterText(_field, 'half a line');

    await _send(tester, screen.type, [_pipeClosed]);

    expect(find.text(_unavailable), findsOneWidget);
    expect(tester.widget<TextField>(_field).controller!.text, 'half a line');
  });

  for (final (name, event, message) in [
    (
      'writer lost returns to watch and drops input',
      const SupervisorNotice(SupervisorNoticeKind.writerLost),
      'Someone else took over typing.',
    ),
    (
      'a busy writer is named',
      const SupervisorNotice(
        SupervisorNoticeKind.writerBusy,
        detail: 'a paste',
      ),
      'The pane is in use by a paste.',
    ),
    (
      'a refused grant returns to watch',
      const SupervisorNotice(SupervisorNoticeKind.mode),
      'Typing was not allowed.',
    ),
    (
      'a lost typing connection returns to watch',
      _dropped,
      'The typing connection was lost.',
    ),
  ]) {
    testWidgets(name, (tester) async {
      final screen = _Typing();
      await screen.open(tester);
      await screen.grant(tester);
      await tester.enterText(_field, 'not sent');

      await _send(tester, screen.type, [event]);

      expect(find.text('$message Unsent text was dropped.'), findsOneWidget);
      expect(_field, findsNothing);
      expect(find.text('Read-only'), findsOneWidget);
      expect(screen.type.cancelled, 1);
      expect(screen.watch.open, hasLength(2));
      await _send(tester, screen.watch, [_attached, _output]);
      await screen.grant(tester);
      expect(find.textContaining('Unsent text'), findsNothing);
      expect(tester.widget<TextField>(_field).controller!.text, isEmpty);
      expect(screen.sent, isEmpty);
    });
  }

  testWidgets('no Enter follows a refused or lost frame', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);

    await tester.enterText(_field, 'go');
    await _tap(tester, find.text('Type and press Enter'));
    for (final kind in const [
      SupervisorNoticeKind.paneBusy,
      SupervisorNoticeKind.inputLimited,
      SupervisorNoticeKind.writerLost,
    ]) {
      await _send(tester, screen.type, [SupervisorNotice(kind)]);
      await tester.pump(const Duration(seconds: 2));
    }

    expect(screen.sent, [
      [...typedBytes('go'), 0x0d],
    ]);
    expect(find.text('Type and press Enter'), findsNothing);
  });

  for (final (window, keyboard) in const [
    (Size(390, 844), 300.0),
    (Size(844, 390), 200.0),
  ]) {
    testWidgets('the cursor row stays in view, ${window.width} wide', (
      tester,
    ) async {
      final screen = _Typing();
      await screen.open(tester);
      await screen.grant(tester);
      tester.view.physicalSize = window;
      await _send(tester, screen.type, [
        const SupervisorSize(80, 24),
        SupervisorOutput('${'history\r\n' * 60}\x1b[H\x1b[2J\x1b[23;1H> typed'),
      ]);
      _expectCursorInView(tester);

      tester.view.viewInsets = FakeViewPadding(bottom: keyboard);
      await tester.pumpAndSettle();
      _expectCursorInView(tester);
      // Low and wide with the keyboard: the output gets the room of the bar.
      expect(
        find.byType(AppBar),
        window.width > window.height ? findsNothing : findsOneWidget,
      );

      await _send(tester, screen.type, [_pipeClosed]);
      expect(find.text(_unavailable), findsOneWidget);
      _expectCursorInView(tester);

      // A cursor high above empty rows.
      await _send(tester, screen.type, const [
        SupervisorOutput('\x1b[H\x1b[2J> top'),
      ]);
      _expectCursorInView(tester);

      // The reader reaches the history and the pane's last row.
      final model = _model(tester);
      await tester.drag(_view, const Offset(0, 3000));
      await tester.pumpAndSettle();
      expect(_rowsInView(tester).$1, 0);
      await tester.drag(_view, const Offset(0, -3000));
      await tester.pumpAndSettle();
      expect(_rowsInView(tester).$2, model.buffer.lines.length - 1);

      // Input returns the view to the cursor, also from the history.
      await tester.drag(_view, const Offset(0, 3000));
      await tester.pumpAndSettle();
      await _tap(tester, find.text('Enter'));
      await tester.pumpAndSettle();
      _expectCursorInView(tester);
    });
  }

  testWidgets('stop typing returns to watch', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);

    await _tap(tester, find.text('Stop typing'));

    expect(screen.type.cancelled, 1);
    expect(screen.watch.open, hasLength(2));
    expect(
      find.text('Typing stopped. Unsent text was dropped.'),
      findsOneWidget,
    );
  });

  for (final (window, keyboard, scale) in const [
    (Size(390, 844), 0.0, 1.0),
    (Size(844, 390), 0.0, 1.0),
    (Size(844, 390), 200.0, 1.0),
    (Size(844, 390), 0.0, 2.0),
    (Size(844, 390), 200.0, 2.0),
    (Size(411, 731), 331.0, 2.0),
  ]) {
    testWidgets('says in view that input was not delivered, '
        '${window.width} wide, $keyboard keyboard, ${scale}x text', (
      tester,
    ) async {
      tester.platformDispatcher.textScaleFactorTestValue = scale;
      addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
      final screen = _Typing();
      await screen.open(tester);
      await screen.grant(tester);
      tester.view.physicalSize = window;
      tester.view.viewInsets = FakeViewPadding(bottom: keyboard);
      final low = window.width > window.height;
      // A small phone with its keyboard: the note can scroll away, and the
      // field stays in view.
      final tight = !low && keyboard > 0;
      if (tight) tester.view.padding = const FakeViewPadding(top: 24);
      await _send(tester, screen.type, _pane(80, 24));
      await tester.pumpAndSettle();

      // Inside the viewport that clips it, above the keyboard.
      void inView(Finder part) {
        final view = tester.getRect(
          find
              .ancestor(of: part, matching: find.byType(SingleChildScrollView))
              .first,
        );
        final rect = tester.getRect(part);
        expect(rect.top, greaterThanOrEqualTo(view.top));
        expect(rect.bottom, lessThanOrEqualTo(view.bottom));
        expect(view.bottom, lessThanOrEqualTo(window.height - keyboard));
      }

      // The note and the pane's input line are above the keyboard.
      Future<void> says(String note) async {
        await tester.pumpAndSettle();
        expect(find.text(note), findsOneWidget);
        inView(tight ? find.byType(EditableText) : find.text(note));
        _expectCursorInView(tester);
      }

      // In landscape a new text removes the note, so that the field is in view.
      Future<void> edits(String note) async {
        final text = '${tester.widget<TextField>(_field).controller!.text}n';
        await tester.enterText(_field, text);
        await tester.pumpAndSettle();
        expect(find.text(note), low ? findsNothing : findsOneWidget);
        expect(tester.widget<TextField>(_field).controller!.text, text);
        if (low || tight) inView(find.byType(EditableText));
      }

      await tester.enterText(_field, 'unsent');
      for (final (kind, note) in const [
        (
          SupervisorNoticeKind.paneBusy,
          'The pane is in copy mode. That input was not delivered.',
        ),
        (
          SupervisorNoticeKind.inputLimited,
          'Too much input. Some of it was not delivered.',
        ),
      ]) {
        final unsent = tester.widget<TextField>(_field).controller!.text;
        await _send(tester, screen.type, [SupervisorNotice(kind)]);
        await says(note);
        expect(tester.widget<TextField>(_field).controller!.text, unsent);
        await edits(note);
      }

      // The same note returns after the next send.
      await _tap(tester, find.text('Type'));
      const limited = 'Too much input. Some of it was not delivered.';
      await _send(tester, screen.type, const [
        SupervisorNotice(SupervisorNoticeKind.inputLimited),
      ]);
      await says(limited);

      // A joined emoji: the text is typed, Enter is not pressed.
      await tester.enterText(_field, '\u{1F469}\u200D\u{1F4BB}');
      await tester.pumpAndSettle(); // The field scrolls itself into view.
      await _tap(tester, find.text('Type and press Enter'));
      const unentered =
          'Typed without Enter. The controller can drop a character of this text.';
      await says(unentered);
      await edits(unentered);

      // A refused send empties the field, and the note stays.
      screen.accepts = false;
      await _tap(tester, find.text('Type and press Enter'));
      await says('Not sent. The input was dropped.');
      expect(tester.widget<TextField>(_field).controller!.text, isEmpty);
      await edits('Not sent. The input was dropped.');
    });
  }

  testWidgets('an end of access stops typing for good', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);

    await _send(tester, screen.type, [
      const SupervisorEnded(4401, 'access_ended'),
    ]);

    expect(find.text('Your access to this terminal ended.'), findsOneWidget);
    expect(_field, findsNothing);
    expect(find.text('Read-only'), findsOneWidget);
    expect(screen.watch.open, hasLength(1));
  });

  testWidgets('a typing ticket without a sign-in asks for one', (tester) async {
    var asked = 0;
    final screen = _Typing();
    await screen.open(tester, signIn: () => asked++);
    await screen.start(tester);

    screen.type.fail(const SignInRequired());
    await tester.pump();
    await tester.pump();

    expect(asked, 1);
    expect(screen.watch.open, hasLength(1));
  });

  testWidgets('full screen hides Type until the controls are shown', (
    tester,
  ) async {
    const display = MethodChannel('synth_mobile/terminal_display');
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(display, (_) async => null);
    addTearDown(() => messenger.setMockMethodCallHandler(display, null));
    final screen = _Typing();
    await screen.open(tester);

    tester.view.physicalSize = const Size(844, 390);
    await tester.pumpAndSettle();
    expect(find.text('Type'), findsNothing);

    await tester.tapAt(tester.getCenter(_view));
    await tester.pumpAndSettle();
    expect(find.text('Type'), findsOneWidget);
  });

  for (final scale in [1.0, 2.0]) {
    testWidgets('full screen keeps why typing ended, ${scale}x text', (
      tester,
    ) async {
      const display = MethodChannel('synth_mobile/terminal_display');
      final messenger = tester.binding.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(display, (_) async => null);
      addTearDown(() => messenger.setMockMethodCallHandler(display, null));
      tester.platformDispatcher.textScaleFactorTestValue = scale;
      addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
      final screen = _Typing();
      await screen.open(tester);
      await screen.grant(tester);
      tester.view.physicalSize = const Size(844, 390);
      await tester.pumpAndSettle();
      expect(find.byType(AppBar), findsNothing);
      // Each tap shows or hides the controls. The wait keeps two taps apart.
      Future<void> tap() async {
        // Near the top: the lower part of the view is behind the controls.
        await tester.tapAt(tester.getTopLeft(_view) + const Offset(40, 20));
        await tester.pump(const Duration(seconds: 1));
        await tester.pumpAndSettle();
      }

      // A tap while typing keeps the notice about lost input.
      await _send(tester, screen.type, [
        const SupervisorNotice(SupervisorNoticeKind.paneBusy),
      ]);
      for (final bars in [findsOneWidget, findsNothing]) {
        await tap();
        expect(find.byType(AppBar), bars);
        expect(find.textContaining('copy mode'), findsOneWidget);
      }

      await _send(tester, screen.type, [
        const SupervisorNotice(SupervisorNoticeKind.writerLost),
      ]);
      await _send(tester, screen.watch, [_attached, _output]);
      await tester.pumpAndSettle();

      final ended = find.textContaining('Someone else took over typing.');
      expect(find.byType(AppBar), findsNothing);
      expect(ended, findsOneWidget);
      expect(find.text('Type'), findsNothing);

      await tap();
      expect(ended, findsNothing);
      expect(find.text('Type'), findsOneWidget);
      await tap();
      expect(find.byType(AppBar), findsNothing);
      expect(find.byType(SupervisorControls), findsNothing);
    });
  }

  testWidgets('the controls fit above the phone keyboard', (tester) async {
    const display = MethodChannel('synth_mobile/terminal_display');
    final messenger = tester.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(display, (_) async => null);
    addTearDown(() => messenger.setMockMethodCallHandler(display, null));
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);

    // An overflow fails the test by itself.
    tester.view.physicalSize = const Size(844, 390);
    tester.view.viewInsets = const FakeViewPadding(bottom: 220);
    await tester.pumpAndSettle();

    expect(tester.getRect(_field).bottom, lessThanOrEqualTo(390 - 220));
  });

  testWidgets('background releases the reservation', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);
    await tester.enterText(_field, 'not sent');
    await _send(tester, screen.type, [
      const SupervisorNotice(SupervisorNoticeKind.paneBusy),
    ]);

    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    await tester.pump();
    expect(screen.type.cancelled, 1);
    expect(_field, findsNothing);
    expect(find.text('Type'), findsNothing);
    expect(find.text('Typing'), findsNothing);

    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    await _tap(tester, find.text('Reconnect'));
    await _send(tester, screen.watch, [_attached, _output]);
    expect(find.text('Read-only'), findsOneWidget);
    expect(find.textContaining('copy mode'), findsNothing);
    expect(screen.type.open, hasLength(1));
    await screen.grant(tester);
    expect(tester.widget<TextField>(_field).controller!.text, isEmpty);
  });

  testWidgets('a typing connection that the app ends stops the screen', (
    tester,
  ) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.grant(tester);

    unawaited(screen.type.open.last.close());
    await tester.pump();
    await tester.pump();

    expect(find.text('The watch stopped.'), findsOneWidget);
    expect(_field, findsNothing);
  });

  testWidgets('a refused ticket offers a new sign-in', (tester) async {
    final screen = _Typing();
    await screen.open(tester);
    await screen.start(tester);

    screen.type.fail(const ReadForbidden('supervisor_control_required'));
    await tester.pump();
    await tester.pump();

    expect(find.text('Type'), findsNothing);
    await _send(tester, screen.watch, [_attached, _output]);
    await _tap(tester, find.text('Sign in again to control it'));
    await tester.pumpAndSettle();
    expect(find.byType(TerminalScreen), findsNothing);
    expect(screen.signIns, 1);
  });

  test('offers typing only to an owner whose session allows control', () {
    TypingLink open() => throw StateError('not opened');
    PhoneControl control(bool? allowed) => PhoneControl(
      allowed: allowed,
      signInAgain: () {},
      child: const SizedBox(),
    );
    const owner = SupervisorRole.type;

    expect(deskFor(control(true), owner, open), isNotNull);
    expect(deskFor(control(true), SupervisorRole.watch, open), isNull);
    expect(deskFor(control(false), owner, open), isNull);
    expect(deskFor(control(null), owner, open), isNull);
    expect(deskFor(null, owner, open), isNull);
  });

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('typing golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final screen = _Typing();
        await screen.open(tester, mode: mode);
        await screen.grant(tester);
        await tester.pumpAndSettle();

        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/typing_${mode.name}$suffix.png'),
        );
      });

      testWidgets('landscape typing golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final screen = _Typing();
        await screen.open(tester, mode: mode);
        await screen.grant(tester);
        tester.view.physicalSize = const Size(844, 390);
        // The empty lower part is where the keyboard stands.
        tester.view.viewInsets = const FakeViewPadding(bottom: 180);
        await _send(tester, screen.type, _pane(80, 24));
        await tester.pumpAndSettle();
        _expectCursorInView(tester);

        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/typing_landscape_${mode.name}$suffix.png'),
        );

        await _send(tester, screen.type, const [
          SupervisorNotice(SupervisorNoticeKind.paneBusy),
        ]);
        await tester.pumpAndSettle();
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile(
            'goldens/typing_note_landscape_${mode.name}$suffix.png',
          ),
        );
      });
    }
  }
}

/// The team card with its owner actions, against a stand-in controller.
class _Owned implements FactoryTransport {
  final posts = <String>[];
  Map<String, Object?> row = {
    'id': 7,
    'actor_id': 4,
    'preset_id': 2,
    'state': 'running',
    'my_role': 'type',
    'can_restart': true,
    'can_resume': true,
  };
  // Null: no answer comes. 'done': the state that the request asks for.
  (int, String)? answer = (200, 'done');
  Completer<void>? hold; // A POST waits for it.
  int changed = 0, signIns = 0;
  SupervisorSession? _read; // The session of the last read.
  (int, Map<String, Object?>) options = (200, _choices); // Read at a restart.
  Completer<void>? slow; // That read waits for it.
  final reads = <String>[];

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    if (uri.path.endsWith('/launch-options')) {
      reads.add('${uri.queryParameters}');
      final (status, body) = options; // As it was when the read started.
      await slow?.future;
      return FactoryResponse(status, utf8.encode(jsonEncode(body)));
    }
    if (post == null)
      return FactoryResponse(200, utf8.encode(jsonEncode([row])));
    posts.add('${uri.pathSegments.last} ${post['mode'] ?? ''}'.trim());
    await hold?.future;
    final (status, body) = answer ?? (throw TimeoutException('post'));
    final state = uri.pathSegments.last == 'stop' ? 'stopped' : 'running';
    return FactoryResponse(
      status,
      utf8.encode(body == 'done' ? '{"state":"$state"}' : body),
    );
  }

  @override
  void close() {}

  Future<void> show(
    WidgetTester tester, {
    bool? allowed = true,
    Brightness mode = Brightness.light,
    bool stale = false,
    bool sameRead = false, // A rebuild of the page without a new read.
  }) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(390, 844);
    addTearDown(tester.view.reset);
    final origin = Uri.parse('http://127.0.0.1:8000');
    final client = FactoryClient(
      transport: this,
      credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
    );
    addTearDown(client.close);
    final session = sameRead
        ? _read!
        : _read = (await client.supervisorSessions(origin)).single;
    await tester.pumpWidget(
      MaterialApp(
        debugShowCheckedModeBanner: false,
        theme: blueHourTheme(mode),
        home: PhoneControl(
          allowed: allowed,
          signInAgain: () => signIns++,
          child: Scaffold(
            body: SingleChildScrollView(
              padding: const EdgeInsets.all(20),
              child: SupervisorCard(
                look: (session: session, failure: null),
                onWatch: _unused,
                actions: (session) => SupervisorActions(
                  session: session,
                  client: client,
                  origin: origin,
                  onChanged: stale ? null : () => changed++,
                  onSignInRequired: () => fail('Unexpected sign-in request.'),
                ),
              ),
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
  }
}

const _stop = 'Stop Supervisor', _restart = 'Restart Supervisor';
const _startAgain = 'Start again';

const _choices = <String, Object?>{
  'team_models': <Object?>[],
  'permission_modes': ['unattended'],
  'efforts': <Object?>[],
};
const _words =
    'The host is low on memory. New work waits until this ends. You can '
    'start anyway.';
const _warned = (200, <String, Object?>{..._choices, 'host_warning': _words});
const _reading = 'Reading the host warning…';

_Owned _running() => _Owned()..row['provider'] = 'claude-code';

Future<void> _choose(WidgetTester tester, String action, String answer) async {
  await _tap(tester, find.text(action));
  await tester.pumpAndSettle();
  await _tap(tester, find.text(answer));
  await tester.pumpAndSettle();
}

void _actionTests() {
  testWidgets('only an owner with control gets stop and restart', (
    tester,
  ) async {
    for (final (allowed, role) in [
      (false, 'type'),
      (null, 'type'),
      (true, 'watch'),
    ]) {
      final owned = _Owned()..row['my_role'] = role;
      await owned.show(tester, allowed: allowed);
      expect(find.text(_stop), findsNothing, reason: '$allowed $role');
      expect(find.text(_restart), findsNothing, reason: '$allowed $role');
    }
    final owned = _Owned()..row['can_restart'] = false;
    await owned.show(tester);
    expect(find.text(_stop), findsOneWidget);
    expect(find.text(_restart), findsNothing);
  });

  testWidgets('a running request or a stale page turns the buttons off', (
    tester,
  ) async {
    bool off(String label) =>
        tester
            .widget<ButtonStyleButton>(
              find.ancestor(
                of: find.text(label),
                matching: find.byWidgetPredicate((w) => w is TextButton),
              ),
            )
            .onPressed ==
        null;
    final owned = _Owned()..hold = Completer<void>();
    await owned.show(tester, stale: true);
    expect((off(_stop), off(_restart)), (true, true));

    await owned.show(tester);
    await _choose(tester, _stop, 'Stop');
    expect((off(_stop), off(_restart)), (true, true));
    // The answer arrives after the card went away.
    await tester.pumpWidget(const SizedBox());
    owned.hold!.complete();
    await tester.pumpAndSettle();
    expect(owned.posts, ['stop']);
  });

  testWidgets('a card that lost control while asking sends nothing', (
    tester,
  ) async {
    final owned = _Owned();
    await owned.show(tester);
    await _tap(tester, find.text(_stop));
    await tester.pumpAndSettle();
    await owned.show(tester, allowed: false);
    await _tap(tester, find.text('Stop'));
    await tester.pumpAndSettle();
    expect(owned.posts, isEmpty);
  });

  testWidgets('stop asks once', (tester) async {
    final owned = _Owned();
    await owned.show(tester);

    await _choose(tester, _stop, 'Cancel');
    expect(owned.posts, isEmpty);
    await _choose(tester, _stop, 'Stop');

    expect(owned.posts, ['stop']);
    expect(owned.changed, 1);
    expect(find.text('Your Supervisor stopped.'), findsOneWidget);
  });

  testWidgets('a stopped Supervisor starts again, resumed or fresh', (
    tester,
  ) async {
    final owned = _Owned()..row['state'] = 'stopped';
    await owned.show(tester);
    expect(find.text(_stop), findsNothing);
    expect(find.text(_restart), findsNothing);

    await _choose(tester, _startAgain, 'Cancel');
    expect(owned.posts, isEmpty);
    await _choose(tester, _startAgain, 'Resume the last conversation');
    await _choose(tester, _startAgain, 'Start fresh');

    expect(owned.posts, ['restart resume', 'restart plain']);
    expect(find.text('Your Supervisor started again.'), findsOneWidget);
  });

  testWidgets('resume is hidden when it is not possible', (tester) async {
    final owned = _Owned()..row['can_resume'] = false;
    await owned.show(tester);
    await _tap(tester, find.text(_restart));
    await tester.pumpAndSettle();
    expect(find.text('Start fresh'), findsOneWidget);
    expect(find.text('Resume the last conversation'), findsNothing);
  });

  testWidgets('an unproven end says why', (tester) async {
    final owned = _Owned()
      ..answer = (409, '{"detail":"supervisor_end_unproven"}');
    await owned.show(tester);
    await _choose(tester, _restart, 'Start fresh');
    expect(
      find.textContaining('could not confirm that its process ended'),
      findsOneWidget,
    );
    expect(find.text('Sign in again to control it'), findsNothing);
  });

  testWidgets('changed teams have their own text and no form', (tester) async {
    final owned = _Owned()
      ..answer = (409, '{"detail":"supervisor_launch_context_changed"}');
    await owned.show(tester);
    await _choose(tester, _restart, 'Start fresh');
    expect(
      find.text(
        'Your teams changed. The Supervisor was not restarted. Refresh the '
        'page.',
      ),
      findsOneWidget,
    );
    expect(find.text('Launch your Supervisor'), findsNothing);
  });

  testWidgets('a 200 claims only what it says', (tester) async {
    final owned = _Owned()..answer = (200, '{"state":"stopping"}');
    await owned.show(tester);
    await _choose(tester, _stop, 'Stop');
    expect(find.textContaining('still stopping'), findsOneWidget);
    expect(find.text('Your Supervisor stopped.'), findsNothing);
    owned.answer = (200, 'not json');
    await _choose(tester, _stop, 'Stop');
    expect(find.textContaining('No clear answer came.'), findsOneWidget);
    expect(find.text('Your Supervisor stopped.'), findsNothing);
  });

  testWidgets('a later read of another state drops the result', (tester) async {
    final owned = _Owned();
    await owned.show(tester);
    await _choose(tester, _stop, 'Stop');
    final done = find.text('Your Supervisor stopped.');
    await owned.show(
      tester,
      sameRead: true,
    ); // No read: the old state is still on the page.
    owned.row['state'] = 'stopped';
    await owned.show(tester); // The read directly after the stop.
    await owned.show(tester);
    expect(done, findsOneWidget);
    owned.row['state'] = 'running';
    await owned.show(tester);
    expect(done, findsNothing);
    // A new result starts again from its own first read.
    await _choose(tester, _restart, 'Start fresh');
    await owned.show(tester);
    expect(find.text('Your Supervisor restarted.'), findsOneWidget);
  });

  testWidgets('another session drops the result of a restart', (tester) async {
    final owned = _Owned();
    await owned.show(tester);
    await _choose(tester, _restart, 'Start fresh');
    final done = find.text('Your Supervisor restarted.');
    owned.row['id'] = 8;
    await owned.show(tester);
    await owned.show(tester);
    expect(done, findsOneWidget);
    owned.row['id'] = 9;
    await owned.show(tester);
    expect(done, findsNothing);
  });

  testWidgets('still stopping goes when a read shows the end', (tester) async {
    for (final reads in [
      ['stopping', 'stopped'],
      ['stopped'],
      ['lost'],
      ['failed'],
    ]) {
      await tester.pumpWidget(const SizedBox());
      final owned = _Owned()..answer = (200, '{"state":"stopping"}');
      await owned.show(tester);
      await _choose(tester, _stop, 'Stop');
      for (final state in reads) {
        expect(find.textContaining('still stopping'), findsOneWidget);
        owned.row['state'] = state;
        await owned.show(tester);
      }
      expect(
        find.textContaining('still stopping'),
        findsNothing,
        reason: '$reads',
      );
    }
  });

  testWidgets('a refusal goes with the state, the sign-in offer stays', (
    tester,
  ) async {
    final owned = _Owned()
      ..answer = (403, '{"detail":"supervisor_control_required"}');
    await owned.show(tester);
    await _choose(tester, _stop, 'Stop');
    final refusal = find.text('This sign-in cannot control the Supervisor.');
    await owned.show(tester);
    await owned.show(tester);
    expect(refusal, findsOneWidget);
    owned.row['state'] = 'stopped';
    await owned.show(tester);
    expect(refusal, findsNothing);
    expect(find.text('Sign in again to control it'), findsOneWidget);
  });

  testWidgets('no answer shows what the list says', (tester) async {
    final owned = _Owned()..answer = null;
    await owned.show(tester);
    await _choose(tester, _stop, 'Stop');
    expect(
      find.text(
        'No clear answer came. The list shows the same session: running.',
      ),
      findsOneWidget,
    );
    owned.row['id'] = 9;
    await _choose(tester, _restart, 'Start fresh');
    expect(find.textContaining('a new session'), findsOneWidget);
    expect(owned.posts, ['stop', 'restart plain']);
  });

  testWidgets('a refused stop or restart offers a new sign-in', (tester) async {
    for (final (action, answer) in [
      (_stop, 'Stop'),
      (_restart, 'Start fresh'),
    ]) {
      final owned = _Owned()
        ..answer = (403, '{"detail":"supervisor_control_required"}');
      await owned.show(tester);
      await _choose(tester, action, answer);
      await _tap(tester, find.text('Sign in again to control it'));
      expect(owned.signIns, 1, reason: action);
      await tester.pumpWidget(const SizedBox());
    }
    final other = _Owned()..answer = (403, '{"detail":"not_team_director"}');
    await other.show(tester);
    await _choose(tester, _stop, 'Stop');
    expect(find.textContaining('not_team_director'), findsOneWidget);
    expect(find.text('Sign in again to control it'), findsNothing);
  });

  testWidgets('restart shows the host warning, and the person can go on', (
    tester,
  ) async {
    final owned = _running()..options = _warned;
    await owned.show(tester);
    await _choose(tester, _stop, 'Cancel');
    expect(owned.reads, isEmpty); // A stop has no warning.

    await _tap(tester, find.text(_restart));
    await tester.pumpAndSettle();
    expect(find.text(_words), findsOneWidget);
    expect(owned.reads, ['{preset_id: 2, provider: claude-code}']);
    await _tap(tester, find.text('Start fresh'));
    await tester.pumpAndSettle();
    expect(owned.posts, ['restart plain']);
  });

  for (final (name, answer) in [
    ('a factory without the field', (200, _choices)),
    ('an older factory', (404, <String, Object?>{})),
    ('a refused read', (403, <String, Object?>{'detail': 'not_team_director'})),
  ]) {
    testWidgets('$name asks to restart without a warning', (tester) async {
      final owned = _running()..options = answer;
      await owned.show(tester);
      await _tap(tester, find.text(_restart));
      await tester.pumpAndSettle();
      expect(find.byIcon(Icons.warning_amber_outlined), findsNothing);
      expect(find.text(_reading), findsNothing);
      await _tap(tester, find.text('Start fresh'));
      await tester.pumpAndSettle();
      expect(owned.posts, ['restart plain']);
    });
  }

  testWidgets('a slow read offers only Cancel, and no more after 3 seconds', (
    tester,
  ) async {
    final owned = _running()
      ..options = _warned
      ..slow = Completer<void>();
    await owned.show(tester);
    await _tap(tester, find.text(_restart));
    await tester.pump(const Duration(seconds: 2));
    expect(find.text(_reading), findsOneWidget);
    expect(find.text('Cancel'), findsOneWidget);
    expect(find.text('Start fresh'), findsNothing);
    expect(find.text('Resume the last conversation'), findsNothing);

    await tester.pump(const Duration(seconds: 2));
    await tester.pumpAndSettle();
    expect(find.text('Start fresh'), findsOneWidget);
    // The answer that comes now changes nothing in the open question.
    owned.slow!.complete();
    await tester.pumpAndSettle();
    expect(find.text(_words), findsNothing);
  });

  testWidgets('cancel during the read sends nothing and drops its answer', (
    tester,
  ) async {
    final late = Completer<void>();
    final owned = _running()
      ..options = _warned
      ..slow = late;
    await owned.show(tester);
    await _tap(tester, find.text(_restart));
    await tester.pump(const Duration(seconds: 1));
    await _tap(tester, find.text('Cancel'));
    await tester.pumpAndSettle();

    owned
      ..options = (200, _choices)
      ..slow = null;
    await _tap(tester, find.text(_restart));
    late.complete();
    await tester.pumpAndSettle();
    expect(find.text(_words), findsNothing);
    expect(owned.posts, isEmpty);
    await tester.pump(const Duration(seconds: 3)); // Ends the first limit.
  });

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('restart warning golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        final owned = _running()..options = _warned;
        await owned.show(tester, mode: mode);
        await _tap(tester, find.text(_restart));
        await tester.pumpAndSettle();
        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/restart_warning_${mode.name}$suffix.png'),
        );
      });
    }
  }

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('actions golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        await _Owned().show(tester, mode: mode);
        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile(
            'goldens/supervisor_actions_${mode.name}$suffix.png',
          ),
        );
      });
    }
  }
}
