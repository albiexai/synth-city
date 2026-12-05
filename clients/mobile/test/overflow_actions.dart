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

Future<void> refreshVisible(WidgetTester t) async {
  await chooseOverflow(t, 'Refresh');
  await t.pumpAndSettle();
}

Future<void> expectRefreshDisabled(WidgetTester t) async {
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
