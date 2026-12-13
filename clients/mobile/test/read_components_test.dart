import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/read_components.dart';

double _contrast(Color a, Color b) {
  final l1 = a.computeLuminance(), l2 = b.computeLuminance();
  return l1 > l2 ? (l1 + .05) / (l2 + .05) : (l2 + .05) / (l1 + .05);
}

void main() {
  testWidgets('the card header and body have independent keyboard actions', (
    t,
  ) async {
    final visits = <String>[];
    await t.pumpWidget(
      MaterialApp(
        theme: blueHourTheme(Brightness.light),
        home: Scaffold(
          body: ReadCard(
            selected: true,
            onTap: () => visits.add('work'),
            child: const Text('Work item'),
            header: TextButton(
              onPressed: () => visits.add('github'),
              child: const Text('Open on GitHub'),
            ),
          ),
        ),
      ),
    );
    for (final label in ['Open on GitHub', 'Work item']) {
      final semantics = t.getSemantics(find.text(label)).getSemanticsData();
      expect(semantics.label, label);
      expect(semantics.hasAction(SemanticsAction.tap), isTrue);
      await t.sendKeyEvent(LogicalKeyboardKey.tab);
      await t.pump();
      await t.sendKeyEvent(LogicalKeyboardKey.enter);
      await t.pump();
    }
    expect(visits, ['github', 'work']);
    await expectLater(t, meetsGuideline(androidTapTargetGuideline));
  });

  testWidgets('a wrapped stale message leaves its inline Retry reachable at 200%', (t) async {
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    var retries = 0;
    const message = 'Refresh failed. Showing the last overview.';
    await t.pumpWidget(
      MaterialApp(
        theme: blueHourTheme(Brightness.light),
        home: Scaffold(
          body: SizedBox(
            width: 320,
            child: ReadStaleBanner(message: message, onRetry: () => retries++),
          ),
        ),
      ),
    );
    final retry = find.widgetWithText(TextButton, 'Retry');
    expect(t.getRect(find.text(message)).right, lessThan(t.getRect(retry).left));
    expect(find.semantics.byLabel(message), findsOne);
    expect(t.getSemantics(retry).getSemanticsData().hasAction(SemanticsAction.tap), isTrue);
    expect(t.getSize(retry).shortestSide, greaterThanOrEqualTo(48));
    await t.tap(retry);
    expect(retries, 1);
    expect(t.takeException(), isNull);
  });

  for (final mode in Brightness.values) {
    testWidgets('$mode chips wrap and retain contrast at 200%', (t) async {
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      const labels = ['Waiting for input', 'Running', 'Needs attention'];
      await t.pumpWidget(
        MaterialApp(
          theme: blueHourTheme(mode),
          home: Scaffold(
            body: SizedBox(
              width: 180,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  for (final tone in ChipTone.values)
                    StatusChip(
                      label: labels[tone.index],
                      icon: Icons.schedule,
                      tone: tone,
                    ),
                ],
              ),
            ),
          ),
        ),
      );
      for (final label in labels) {
        final text = find.text(label);
        final chip = find.ancestor(of: text, matching: find.byType(StatusChip));
        final bounds = t.getRect(chip);
        expect(bounds.width, lessThanOrEqualTo(180));
        expect(text.hitTestable(), findsOneWidget);
        expect(t.getRect(text).right, lessThanOrEqualTo(bounds.right));
      }
      await expectLater(t, meetsGuideline(textContrastGuideline));
      expect(t.takeException(), isNull);
    });

    testWidgets('$mode chip ink, icon and border contrast on page and cards', (t) async {
      for (final host in ['page', 'card', 'selected card']) {
        final chips = Column(
          children: [
            for (final tone in ChipTone.values)
              StatusChip(label: tone.name, icon: Icons.schedule, tone: tone),
          ],
        );
        await t.pumpWidget(
          MaterialApp(
            theme: blueHourTheme(mode),
            home: Scaffold(
              body: host == 'page' ? chips : ReadCard(selected: host == 'selected card', child: chips),
            ),
          ),
        );
        for (final tone in ChipTone.values) {
          final chip = find.widgetWithText(StatusChip, tone.name);
          final background = t.element(chip).findAncestorWidgetOfExactType<Material>()!.color!;
          final decoration = t.widget<DecoratedBox>(
            find.descendant(of: chip, matching: find.byType(DecoratedBox)),
          ).decoration as BoxDecoration;
          final fill = Color.alphaBlend(decoration.color!, background);
          final ink = t.widget<Text>(find.text(tone.name)).style!.color!;
          final icon = t.widget<Icon>(find.descendant(of: chip, matching: find.byType(Icon)));
          final border = (decoration.border! as Border).top;
          final reason = '$tone on $host';
          expect(_contrast(ink, fill), greaterThanOrEqualTo(4.5), reason: reason);
          expect(_contrast(icon.color!, fill), greaterThanOrEqualTo(3), reason: reason);
          expect(border.width, 1);
          expect(_contrast(border.color, background), greaterThanOrEqualTo(3), reason: reason);
          expect(_contrast(border.color, fill), greaterThanOrEqualTo(3), reason: reason);
        }
      }
    });
  }
}
