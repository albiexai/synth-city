import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/read_components.dart';

void main() {
  testWidgets('the card and its footer have independent keyboard actions', (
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
            footer: TextButton(
              onPressed: () => visits.add('github'),
              child: const Text('Open on GitHub'),
            ),
          ),
        ),
      ),
    );
    for (final label in ['Work item', 'Open on GitHub']) {
      final semantics = t.getSemantics(find.text(label)).getSemanticsData();
      expect(semantics.label, label);
      expect(semantics.hasAction(SemanticsAction.tap), isTrue);
      await t.sendKeyEvent(LogicalKeyboardKey.tab);
      await t.pump();
      await t.sendKeyEvent(LogicalKeyboardKey.enter);
      await t.pump();
    }
    expect(visits, ['work', 'github']);
    await expectLater(t, meetsGuideline(androidTapTargetGuideline));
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
  }
}
