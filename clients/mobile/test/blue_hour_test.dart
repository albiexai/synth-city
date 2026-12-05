import 'dart:io';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/read_components.dart';

import '../tool/generate_blue_hour.dart' show cssColors;

void main() {
  test('Blue Hour mobile tokens match frontend/src/index.css', () {
    final css = File('../../frontend/src/index.css').readAsStringSync();
    for (final brightness in Brightness.values) {
      final dark = brightness == Brightness.dark;
      final source = cssColors(css, dark ? '.dark' : ':root');
      final theme = blueHourTheme(brightness);
      final c = theme.colorScheme;
      final roles = theme.extension<BlueHourRoles>()!;
      final actual = <String, Color>{
        'background': theme.scaffoldBackgroundColor,
        'foreground': c.onSurface,
        'card': c.surfaceContainer,
        'popover': c.surfaceContainerHigh,
        'primary': c.primary,
        'primary-foreground': c.onPrimary,
        'secondary': c.secondaryContainer,
        'secondary-foreground': c.onSecondaryContainer,
        'muted': c.surfaceContainerHighest,
        'muted-foreground': c.onSurfaceVariant,
        'accent': roles.accent,
        'accent-foreground': roles.onAccent,
        'success': roles.success,
        'success-foreground': roles.onSuccess,
        'warning': roles.warning,
        'warning-foreground': roles.onWarning,
        'destructive': c.error,
        'destructive-foreground': c.onError,
        'info': c.secondary,
        'info-foreground': c.onSecondary,
        'border': c.outlineVariant,
        'ring': theme.inputDecorationTheme.focusedBorder!.borderSide.color,
      };
      expect(
        actual.map((key, color) => MapEntry(key, color.toARGB32())),
        source,
        reason:
            '$brightness: regenerate with dart tool/generate_blue_hour.dart',
      );
      final values = dark ? 'values-night' : 'values';
      final styles = File('android/app/src/main/res/$values/blue_hour.xml');
      final launch = RegExp(
        r'<color\s+name="launch_background">\s*#([\da-fA-F]{6})\s*</color>',
      ).firstMatch(styles.readAsStringSync());
      expect(launch, isNotNull, reason: 'Missing launch_background in $styles');
      expect(
        0xff000000 | int.parse(launch![1]!, radix: 16),
        source['background'],
        reason: 'Android $values launch_background must match --background',
      );
    }
  });

  for (final brightness in Brightness.values) {
    final theme = blueHourTheme(brightness);
    final c = theme.colorScheme;
    final roles = theme.extension<BlueHourRoles>()!;

    test('$brightness foregrounds meet WCAG AA on their surfaces', () {
      for (final surface in [
        theme.scaffoldBackgroundColor,
        c.surfaceContainer,
        c.surfaceContainerHigh,
        c.surfaceContainerHighest,
      ]) {
        _aa('Body', c.onSurface, surface);
        _aa('Supporting text', c.onSurfaceVariant, surface);
        _aa('Action and link', c.primary, surface);
        _aa('Input error', c.error, surface);
        _aa('Control outline', c.outline, surface, minimum: 3);
      }
      _aa('Filled action', c.onPrimary, c.primary);
      _aa('Selected team', roles.onAccent, roles.accent);
      _aa('Healthy', roles.onSuccess, roles.success);
      _aa('Director attention', roles.onWarning, roles.warning);
      _aa('Secondary', c.onSecondaryContainer, c.secondaryContainer);
      _aa('Error', c.onErrorContainer, c.errorContainer);
      final overlay = theme.appBarTheme.systemOverlayStyle!;
      Color icons(Brightness? mode) =>
          mode == Brightness.dark ? Colors.black : Colors.white;
      _aa(
        'Status bar',
        icons(overlay.statusBarIconBrightness),
        overlay.statusBarColor!,
      );
      _aa(
        'System navigation',
        icons(overlay.systemNavigationBarIconBrightness),
        overlay.systemNavigationBarColor!,
      );
    });

    testWidgets('$brightness buttons and selected rows render legibly', (
      tester,
    ) async {
      await tester.pumpWidget(
        MaterialApp(
          theme: theme,
          home: Scaffold(
            appBar: AppBar(
              actions: [
                IconButton(onPressed: () {}, icon: const Icon(Icons.refresh)),
                const IconButton(onPressed: null, icon: Icon(Icons.sync)),
              ],
            ),
            body: Column(
              children: [
                OutlinedButton(onPressed: () {}, child: const Text('Filter')),
                const OutlinedButton(onPressed: null, child: Text('Load more')),
                FilledButton(onPressed: () {}, child: const Text('Connect')),
                ReadNotice(
                  icon: Icons.cloud_off,
                  title: 'Offline',
                  message: 'No connection',
                  action: 'Retry',
                  onAction: () {},
                ),
                ListTile(
                  title: const Text('Selected team'),
                  trailing: const Icon(Icons.check),
                  selected: true,
                  onTap: () {},
                ),
              ],
            ),
            bottomNavigationBar: NavigationBar(
              destinations: const [
                NavigationDestination(icon: Icon(Icons.home), label: 'Overview'),
                NavigationDestination(icon: Icon(Icons.group), label: 'Teams'),
              ],
            ),
          ),
        ),
      );
      Color label(String text) => tester
          .widget<RichText>(
            find.descendant(
              of: find.text(text),
              matching: find.byType(RichText),
            ),
          )
          .text
          .style!
          .color!;
      Color icon(IconData glyph) => tester
          .widget<RichText>(
            find.descendant(
              of: find.byIcon(glyph),
              matching: find.byType(RichText),
            ),
          )
          .text
          .style!
          .color!;
      Color surface(Type component) => tester
          .widget<Material>(
            find.descendant(
              of: find.byType(component),
              matching: find.byType(Material),
            ).first,
          )
          .color!;
      final page = surface(Scaffold);
      final card = surface(ReadNotice);
      final appBar = surface(AppBar);
      final bar = surface(NavigationBar);
      final selected = tester
          .widgetList<NavigationIndicator>(find.byType(NavigationIndicator))
          .singleWhere((indicator) => indicator.animation.isCompleted)
          .color!;
      expect(selected, roles.accent);
      expect(icon(Icons.home), roles.onAccent);
      expect(icon(Icons.group), c.onSurfaceVariant);
      _aa('Selected tab icon', icon(Icons.home), selected);
      _aa('Inactive tab icon', icon(Icons.group), bar);
      _aa('Selected tab label', label('Overview'), bar);
      _aa('Inactive tab label', label('Teams'), bar);
      expect(icon(Icons.refresh), c.onSurface);
      expect(icon(Icons.sync), c.onSurfaceVariant);
      _aa('App bar chrome', icon(Icons.refresh), appBar);
      expect(label('Filter'), c.onSurface);
      _aa('Filter on page', label('Filter'), page);
      expect(label('Retry'), c.primary);
      _aa('Retry on card', label('Retry'), card);
      expect(label('Load more'), c.onSurfaceVariant);
      expect(label('Connect'), c.onPrimary);
      expect(label('Selected team'), roles.onAccent);
      expect(icon(Icons.check), roles.onAccent);
      expect(theme.listTileTheme.selectedTileColor, roles.accent);
    });
  }
}

void _aa(String role, Color ink, Color fill, {double minimum = 4.5}) {
  final a = Color.alphaBlend(ink, fill).computeLuminance();
  final b = fill.computeLuminance();
  final ratio = (math.max(a, b) + 0.05) / (math.min(a, b) + 0.05);
  expect(ratio, greaterThanOrEqualTo(minimum), reason: '$role: $ink on $fill');
}
