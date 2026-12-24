import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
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

  void send(SupervisorTerminalEvent event) => open.last.add(event);
}

Future<_Feeds> _watch(
  WidgetTester tester, {
  VoidCallback? signIn,
  Brightness mode = Brightness.light,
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
        connect: () => supervisorFeed(feeds.call()),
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

  testWidgets('clears the terminal when access ends', (tester) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [
      _attached,
      _pipeClosed,
      const SupervisorEnded(4401, 'access_ended'),
    ]);

    expect(find.text('Your access to this terminal ended.'), findsOneWidget);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text(_unavailable), findsNothing);
    expect(find.text('Reconnect'), findsNothing);
    expect(_view, findsNothing);
  });

  for (final (code, message) in [
    (4404, 'The Supervisor terminal has ended.'),
    (4403, 'The controller refused this connection.'),
  ]) {
    testWidgets('close code $code stops for good', (tester) async {
      final feeds = await _watch(tester);
      await _send(tester, feeds, [_attached, SupervisorEnded(code, '')]);
      for (final state in [
        AppLifecycleState.inactive,
        AppLifecycleState.resumed,
      ]) {
        tester.binding.handleAppLifecycleStateChanged(state);
        await tester.pump();
      }

      expect(find.text(message), findsOneWidget);
      expect(find.text('Reconnect'), findsNothing);
    });
  }

  testWidgets('a lost connection offers Reconnect, which watches anew', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    [_attached, _pipeClosed, _dropped].forEach(feeds.send);
    unawaited(feeds.open.last.close()); // As the real watch does.
    await _send(tester, feeds, const []);

    expect(find.text('Ended'), findsOneWidget);
    expect(feeds.cancelled, 1);
    await tester.tap(find.text('Reconnect'));
    await tester.pumpAndSettle();
    expect(feeds.open, hasLength(2));
    expect(find.text(_unavailable), findsNothing);
  });

  testWidgets('a failed connection offers Reconnect', (tester) async {
    final feeds = await _watch(tester);
    feeds.open.last.addError(const FactoryReadException());
    await tester.pump();
    await tester.pump();

    expect(find.text('Failed'), findsOneWidget);
    expect(find.text('Unable to watch this terminal.'), findsOneWidget);
    expect(find.text('Reconnect'), findsOneWidget);
  });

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
    testWidgets('${error.runtimeType} offers no Reconnect', (tester) async {
      final feeds = await _watch(tester);
      feeds.open.last.addError(error);
      await tester.pump();
      await tester.pump();

      expect(find.text(message), findsOneWidget);
      expect(find.text('Reconnect'), findsNothing);
    });
  }

  testWidgets('a 401 goes to the app', (tester) async {
    var asked = 0;
    final feeds = await _watch(tester, signIn: () => asked++);
    feeds.open.last.addError(const SignInRequired());
    await tester.pump();
    await tester.pump();

    expect(asked, 1);
  });

  testWidgets('a stream that ends without an event says it stopped', (
    tester,
  ) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached]);
    unawaited(feeds.open.last.close());
    await tester.pump();
    await tester.pump();

    expect(find.text('The watch stopped.'), findsOneWidget);
    expect(find.text('Ended'), findsOneWidget);
    expect(find.text('Reconnect'), findsNothing);
  });

  testWidgets('leaving the screen cancels the watch', (tester) async {
    final feeds = await _watch(tester);
    await _send(tester, feeds, [_attached]);
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.pump();

    expect(feeds.cancelled, 1);
  });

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
}
