import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/supervisor_card.dart';
import 'package:synth_mobile/supervisor_keys.dart';
import 'package:synth_mobile/supervisor_screen.dart';
import 'package:synth_mobile/terminal_screen.dart';
import 'package:xterm2/xterm.dart' as xterm;

import 'golden_fonts.dart';

const _privacy = MethodChannel('synth_mobile/privacy');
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
  TerminalDesk? desk,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(390, 844);
  addTearDown(tester.view.reset);
  final messenger = tester.binding.defaultBinaryMessenger;
  messenger.setMockMethodCallHandler(_privacy, (_) async => true);
  addTearDown(() => messenger.setMockMethodCallHandler(_privacy, null));
  final feeds = _Feeds();
  await tester.pumpWidget(
    MaterialApp(
      debugShowCheckedModeBanner: false,
      theme: blueHourTheme(mode),
      home: TerminalScreen(
        memberName: 'Supervisor',
        connect: () => keepWatching(feeds.call),
        desk: desk,
        onSignInRequired: signIn ?? () => fail('Unexpected sign-in request.'),
      ),
    ),
  );
  await tester.pumpAndSettle();
  return feeds;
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

  _controlTests();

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

void _unused(int id) {}

/// The controls alone. Returns what they send.
Future<List<List<int>>> _controls(WidgetTester tester) async {
  final sent = <List<int>>[];
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(
        body: SupervisorControls(
          onSend: (bytes) {
            sent.add(bytes);
            return true;
          },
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
    await _tap(tester, find.byTooltip('Send text'));
    expect(sent, isEmpty);

    await tester.enterText(_field, 'ls\t-a');
    await _tap(tester, find.byTooltip('Send text'));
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

  testWidgets('the text field learns and keeps nothing', (tester) async {
    await _controls(tester);

    final field = tester.widget<TextField>(_field);
    expect(field.autocorrect, isFalse);
    expect(field.enableSuggestions, isFalse);
    expect(field.enableIMEPersonalizedLearning, isFalse);
    expect(field.restorationId, isNull);
  });

  testWidgets('waits after Esc before the next send', (tester) async {
    final sent = await _controls(tester);

    await _tap(tester, find.text('Esc'));
    await tester.enterText(_field, 'q');
    await _tap(tester, find.text('Enter'));
    await _tap(tester, find.byTooltip('Send text'));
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
