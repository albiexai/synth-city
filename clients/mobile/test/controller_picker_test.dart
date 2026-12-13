import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/controller_picker.dart';
import 'package:synth_mobile/recent_controllers.dart';

import 'recent_history_fixture.dart';

const channel = MethodChannel('synth_mobile/recent_controllers');

Future<void> openPicker(
  WidgetTester tester, {
  required Future<Object?> Function(MethodCall) storage,
  required ValueChanged<Uri?> onClose,
  ValueChanged<Uri>? onForget,
  double scale = 1,
}) async {
  mockShortcutSessions();
  final messenger = tester.binding.defaultBinaryMessenger;
  messenger.setMockMethodCallHandler(channel, storage);
  addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
  final recents = RecentControllers();
  addTearDown(recents.dispose);
  await tester.pumpWidget(
    MaterialApp(
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context).copyWith(textScaler: TextScaler.linear(scale)),
        child: child!,
      ),
      home: Scaffold(
        body: Builder(
          builder: (context) => TextButton(
            onPressed: () async => onClose(
              await showDialog<Uri>(
                context: context,
                builder: (_) => ControllerPicker(
                  current: Uri.parse('https://current.invalid'),
                  recents: recents,
                  onForget: onForget,
                ),
              ),
            ),
            child: const Text('Open picker'),
          ),
        ),
      ),
    ),
  );
  await tester.tap(find.text('Open picker'));
  await tester.pumpAndSettle();
}

String draft(WidgetTester tester) =>
    tester.widget<TextField>(find.byType(TextField)).controller!.text;

void main() {
  const first = 'https://one.invalid';
  const second = 'https://two.invalid:8443';
  final pair = jsonEncode([
    {'origin': first, 'name': 'Factory'},
    {'origin': second, 'name': 'Factory'},
  ]);

  testWidgets('same-name shortcuts stage distinct addresses until Connect', (
    tester,
  ) async {
    final closed = <Uri?>[];
    await openPicker(
      tester,
      storage: (call) async => call.method == 'read' ? pair : null,
      onClose: closed.add,
    );
    expect(find.text('Factory'), findsNWidgets(2));
    expect(find.text(first), findsOneWidget);
    expect(find.text(second), findsOneWidget);
    expect(draft(tester), 'https://current.invalid');
    await tester.ensureVisible(find.text(second));
    await tester.tap(find.text(second));
    await tester.pumpAndSettle();
    expect(closed, isEmpty);
    expect(draft(tester), second);
    await tester.tap(find.text('Connect'));
    await tester.pumpAndSettle();
    expect(closed, [Uri.parse(second)]);
  });

  testWidgets('forgetting an entry preserves the typed address and its peer', (
    tester,
  ) async {
    final closed = <Uri?>[];
    final events = <String>[];
    await openPicker(
      tester,
      storage: (call) async {
        if (call.method == 'read') return pair;
        events.add('write');
        return null;
      },
      onForget: (origin) => events.add('forget $origin'),
      onClose: closed.add,
    );
    await tester.enterText(find.byType(TextField), 'https://draft.invalid');
    final forget = find.byTooltip('Forget $first');
    await tester.ensureVisible(forget);
    await tester.tap(forget);
    await tester.pumpAndSettle();
    expect(events, ['forget $first', 'write']);
    expect(find.text(first), findsNothing);
    expect(find.text(second), findsOneWidget);
    expect(draft(tester), 'https://draft.invalid');
    expect(closed, isEmpty);
    await tester.tap(find.text('Cancel'));
    await tester.pumpAndSettle();
    expect(closed, [null]);
  });

  testWidgets('late storage failure leaves manual validation and entry usable', (
    tester,
  ) async {
    final read = Completer<String?>();
    final closed = <Uri?>[];
    await openPicker(tester, storage: (_) => read.future, onClose: closed.add);
    await tester.enterText(find.byType(TextField), '$first/private');
    read.completeError(PlatformException(code: 'storage_unavailable'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Local history is unavailable'), findsOneWidget);
    expect(draft(tester), '$first/private');
    await tester.tap(find.text('Connect'));
    await tester.pumpAndSettle();
    expect(find.textContaining('without credentials'), findsOneWidget);
    expect(closed, isEmpty);
    await tester.enterText(find.byType(TextField), '$first/');
    await tester.tap(find.text('Connect'));
    await tester.pumpAndSettle();
    expect(closed, [Uri.parse(first)]);
  });

  testWidgets('large text and keyboard leave all shortcuts and actions reachable', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(360, 640);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.view.resetPhysicalSize);
    final closed = <Uri?>[];
    await openPicker(
      tester,
      storage: (_) async => jsonEncode([
        for (var i = 0; i < 8; i++) {'origin': 'https://station$i.invalid'},
      ]),
      onClose: closed.add,
      scale: 2,
    );
    await tester.showKeyboard(find.byType(TextField));
    tester.view.viewInsets = const FakeViewPadding(bottom: 360);
    addTearDown(tester.view.resetViewInsets);
    await tester.pumpAndSettle();
    final last = find.text('station7.invalid');
    await tester.ensureVisible(last);
    await tester.tap(last);
    await tester.pumpAndSettle();
    expect(draft(tester), 'https://station7.invalid');
    expect(closed, isEmpty);
    final connect = find.text('Connect');
    await tester.ensureVisible(connect);
    await tester.tap(connect);
    await tester.pumpAndSettle();
    expect(closed, [Uri.parse('https://station7.invalid')]);
  });
}
