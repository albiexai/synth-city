import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

Future<void> _openOverflow(WidgetTester t) async {
  await t.tap(find.byTooltip('More options').hitTestable());
  // The underlying read can still be pending (with an animated indicator).
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
}

Future<void> chooseOverflow(WidgetTester t, String label) async {
  await _openOverflow(t);
  await t.tap(find.text(label));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
}

Future<void> tapRefresh(WidgetTester t) async {
  final direct = find.byKey(const ValueKey('overview-refresh')).hitTestable();
  if (direct.evaluate().isEmpty) {
    await chooseOverflow(t, 'Refresh');
  } else {
    await t.tap(direct);
    await t.pump();
  }
}

Future<void> refreshVisible(WidgetTester t) async {
  await tapRefresh(t);
  await t.pumpAndSettle();
}

Future<void> expectRefreshDisabled(WidgetTester t) async {
  final direct = find.byKey(const ValueKey('overview-refresh')).hitTestable();
  if (direct.evaluate().isNotEmpty) {
    expect(t.widget<TextButton>(direct).enabled, isFalse);
    return;
  }
  await _openOverflow(t);
  final refresh = find.text('Refresh');
  await t.tap(refresh, warnIfMissed: false);
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  // An enabled item would have dismissed the menu and started a read.
  expect(refresh, findsOneWidget);
  await t.binding.handlePopRoute();
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
}
