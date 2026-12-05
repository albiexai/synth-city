import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/main.dart' as app;
import 'package:xterm2/xterm.dart' show TerminalView;

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets('watch the seeded owner’s private tmux pane without input', (
    t,
  ) async {
    const id = int.fromEnvironment('TERMINAL_FIXTURE_ITEM');
    expect(id, greaterThan(0), reason: 'Run tool/test_disposable_terminal.sh');
    app.main();
    await t.pumpAndSettle(const Duration(milliseconds: 100));
    final attention = find.byKey(const ValueKey('count-attention'));
    await t.ensureVisible(attention);
    await t.tap(attention);
    await t.pumpAndSettle();
    await t.tap(find.byKey(const ValueKey('work-item-$id')));
    await t.pumpAndSettle();
    final watch = find.byKey(const ValueKey('watch-terminal'));
    await t.ensureVisible(watch);
    await t.tap(watch);

    // Assert a boolean only: never put a terminal buffer into test diagnostics,
    // screenshots, or an artifact. This banner is printed by fake-harness.sh.
    var sawBanner = false;
    for (var i = 0; i < 100 && !sawBanner; i++) {
      await t.pump(const Duration(milliseconds: 100));
      final view = find.byType(TerminalView);
      if (view.evaluate().length == 1) {
        final buffer = t.widget<TerminalView>(view).terminal.buffer;
        sawBanner = buffer.getText().contains('e2e fake ready');
      }
    }
    expect(
      sawBanner,
      isTrue,
      reason: 'The disposable owner’s pane did not render its banner.',
    );
    expect(find.text('Read-only'), findsOneWidget);
    expect(find.text('Live'), findsOneWidget);
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    expect(find.byType(TerminalView), findsNothing);
    expect(find.text('Work item'), findsOneWidget);
  });
}
