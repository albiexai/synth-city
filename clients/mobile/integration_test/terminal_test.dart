import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/main.dart' as app;
import 'package:xterm2/xterm.dart' show TerminalView;

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets('watch distinct disposable panes from Teams and Work', (t) async {
    const team = int.fromEnvironment('TERMINAL_FIXTURE_TEAM');
    const slot = int.fromEnvironment('TERMINAL_FIXTURE_MEMBER_SLOT');
    const item = int.fromEnvironment('TERMINAL_FIXTURE_ITEM');
    for (final id in [team, slot, item]) {
      expect(id, greaterThan(0), reason: 'Run tool/test_disposable_terminal.sh');
    }

    Finder keyed(String key) => find.byKey(ValueKey(key));

    Future<void> waitFor(Finder finder, {bool multiple = false}) async {
      for (var i = 0; i < 100 && finder.evaluate().isEmpty; i++) {
        await t.pump(const Duration(milliseconds: 100));
      }
      expect(finder, multiple ? findsWidgets : findsOneWidget);
    }

    Future<void> tap(Finder finder) async {
      await waitFor(finder);
      await t.ensureVisible(finder);
      await t.pumpAndSettle();
      await t.tap(finder);
      await t.pump();
    }

    Future<void> watchAndReturn(String banner, Finder returnTo, {bool rotate = false}) async {
      // Assert booleans only. Never put pane text in a diagnostic or artifact.
      var sawBanner = false;
      final view = find.byType(TerminalView);
      for (var i = 0; i < 100 && !sawBanner; i++) {
        await t.pump(const Duration(milliseconds: 100));
        if (view.evaluate().length == 1) {
          final terminal = t.widget<TerminalView>(view);
          sawBanner = terminal.terminal.buffer.getText().contains(banner);
        }
      }
      expect(sawBanner, isTrue, reason: 'Expected synthetic pane not rendered.');
      expect(t.widget<TerminalView>(view).readOnly, isTrue);
      expect(find.text('Read-only'), findsOneWidget);
      expect(find.text('Live'), findsOneWidget);
      if (rotate) {
        final model = t.widget<TerminalView>(view).terminal;
        await SystemChrome.setPreferredOrientations([DeviceOrientation.landscapeLeft]);
        for (var i = 0; i < 100 && find.byType(AppBar).evaluate().isNotEmpty; i++) {
          await t.pump(const Duration(milliseconds: 100));
        }
        expect(find.byType(AppBar), findsNothing);
        expect(find.text('Read-only'), findsNothing);
        expect(t.widget<TerminalView>(view).terminal, same(model));
      }
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(view, findsNothing);
      expect(returnTo, findsOneWidget);
      if (rotate) {
        await SystemChrome.setPreferredOrientations([DeviceOrientation.portraitUp]);
        await t.pumpAndSettle();
      }
    }

    addTearDown(() => SystemChrome.setPreferredOrientations([]));
    app.main();
    await waitFor(find.text('http://127.0.0.1:18765'));
    await tap(keyed('nav-teams'));
    await tap(keyed('team-$team'));
    await tap(keyed('open-team-members'));
    final roster = keyed('team-members');
    final member = keyed('watch-member-terminal-$slot');
    // The seeded member can be below the fold in the lazy roster.
    await waitFor(find.text('Watch terminal'), multiple: true);
    await t.scrollUntilVisible(
      member,
      200,
      scrollable: find.descendant(of: roster, matching: find.byType(Scrollable)),
    );
    await tap(member);
    await watchAndReturn('codex e2e fake ready', roster, rotate: true);

    await tap(keyed('nav-overview'));
    await tap(keyed('count-attention'));
    await tap(keyed('work-item-$item'));
    await tap(keyed('watch-terminal'));
    await watchAndReturn('claude e2e fake ready', find.text('Work item'));
  });
}
