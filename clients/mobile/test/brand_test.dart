import 'dart:io';
import 'dart:typed_data';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart' show listEquals;
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/brand.dart';

Future<ByteData> _rgba(Uint8List png, {int? side}) async {
  final codec = await ui.instantiateImageCodec(png);
  try {
    final image = (await codec.getNextFrame()).image;
    try {
      if (side != null) {
        expect((image.width, image.height), (side, side));
      }
      return (await image.toByteData(format: ui.ImageByteFormat.rawRgba))!;
    } finally {
      image.dispose();
    }
  } finally {
    codec.dispose();
  }
}

void _expectSamePixels(ByteData actual, ByteData expected, String path) {
  expect(
    listEquals(Uint8List.sublistView(actual), Uint8List.sublistView(expected)),
    isTrue,
    reason: '$path differs from its source; run tool/generate_brand.sh',
  );
}

void _expectWindowLights(ByteData pixels, int side, String path) {
  // The compact header's four gold windows occupy distinct columns. Look for
  // opaque window interiors, not anti-aliased edges or hidden RGB values.
  const windowRgba = 0xf5c77aff;
  var groups = 0;
  var previousColumnLit = false;
  for (var x = 0; x < side; x++) {
    var lit = false;
    for (var y = 0; y < side; y++) {
      if (pixels.getUint32(4 * (y * side + x)) == windowRgba) {
        lit = true;
        break;
      }
    }
    if (lit && !previousColumnLit) groups++;
    previousColumnLit = lit;
  }
  expect(groups, 4, reason: '$path should show all four #F5C77A windows');
}

void main() {
  late Directory fresh;
  setUpAll(() async {
    fresh = await Directory.systemTemp.createTemp('synth-brand-');
    final generation = await Process.run('bash', [
      'tool/generate_brand.sh',
      fresh.path,
    ]);
    expect(generation.exitCode, 0, reason: '${generation.stderr}');
  });
  tearDownAll(() => fresh.delete(recursive: true));

  testWidgets('toolbar mark matches Android and is decorative', (tester) async {
    await tester.pumpWidget(const MaterialApp(home: SquareMark()));
    final image = tester.widget<Image>(find.byType(Image));
    expect(image.excludeFromSemantics, isTrue);
    await tester.runAsync(() async {
      final key = await (image.image as AssetImage).obtainKey(
        ImageConfiguration.empty,
      );
      final bundled = await key.bundle.load(key.name);
      const name = 'synth_city_mark.png';
      const path = 'android/app/src/main/res/drawable-nodpi/$name';
      final native = await _rgba(File(path).readAsBytesSync(), side: 512);
      _expectWindowLights(native, 512, path);
      _expectSamePixels(
        await _rgba(Uint8List.sublistView(bundled), side: 512),
        native,
        key.name,
      );
      for (final output in [path, 'assets/brand/$name']) {
        _expectSamePixels(
          native,
          await _rgba(File('${fresh.path}/$output').readAsBytesSync(), side: 512),
          output,
        );
      }
    });
  });

  test('Android launcher artwork matches the source at every density', () async {
    const sizes = {
      'mdpi': 48,
      'hdpi': 72,
      'xhdpi': 96,
      'xxhdpi': 144,
      'xxxhdpi': 192,
    };
    for (final density in sizes.entries) {
      final side = density.value;
      final path =
          'android/app/src/main/res/mipmap-${density.key}/ic_launcher.png';
      final actual = await _rgba(File(path).readAsBytesSync(), side: side);
      _expectSamePixels(
        actual,
        await _rgba(File('${fresh.path}/$path').readAsBytesSync(), side: side),
        path,
      );
      // Smaller windows can be entirely anti-aliased at lower densities.
      if (side >= 144) _expectWindowLights(actual, side, path);
    }
  });

  for (final brightness in Brightness.values) {
    testWidgets('$brightness About shows the current app, origin and artwork', (
      tester,
    ) async {
      final origin = Uri.parse('https://disposable-controller.example:8443');
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(390, 720);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      await tester.pumpWidget(
        MaterialApp(
          theme: blueHourTheme(brightness),
          builder: (context, child) => MediaQuery(
            data: MediaQuery.of(
              context,
            ).copyWith(textScaler: TextScaler.linear(2)),
            child: child!,
          ),
          home: AboutScreen(origin: origin),
        ),
      );
      final pubspec = File('pubspec.yaml').readAsLinesSync();
      final version = pubspec.singleWhere((s) => s.startsWith('version:'));
      expect(
        find.text('App version ${version.substring(8).trim()}'),
        findsOneWidget,
      );
      expect(find.text('Controller version Unknown'), findsOneWidget);
      expect(find.text('Read-only by default'), findsOneWidget);
      expect(
        find.text(
          'View work, teams and campaigns. Only your Supervisor can be controlled, and only if you allow it at sign-in.',
        ),
        findsOneWidget,
      );
      await tester.ensureVisible(find.text(origin.origin));
      expect(find.text(origin.origin).hitTestable(), findsOneWidget);
      await expectLater(tester, meetsGuideline(textContrastGuideline));
      await tester.ensureVisible(find.byType(CompactLogo));

      final logo = tester.widget<Image>(find.byType(Image));
      expect(logo.semanticLabel, 'Albiex Synth City');
      final name =
          'albiex-logo-compact${brightness == Brightness.dark ? '-dark' : ''}';
      final source = File('../../frontend/public/$name.svg').readAsStringSync();
      final wordmark = RegExp(
        r'<g\b[^>]*-wordmark"[^>]*>',
      ).firstMatch(source)![0]!;
      final ink = RegExp(r'fill="#([a-fA-F0-9]{6})"').firstMatch(wordmark)![1]!;
      final opaqueInk = int.parse('${ink}ff', radix: 16);

      // Resolve the very ImageProvider About gives Flutter, including
      // density selection. Compare decoded pixels, not filenames, hashes or
      // compressed PNG bytes (zlib implementations can encode them differently).
      await tester.runAsync(() async {
        final provider = logo.image as AssetImage;
        for (var density = 1; density <= 4; density++) {
          final key = await provider.obtainKey(
            ImageConfiguration(devicePixelRatio: density.toDouble()),
          );
          final bytes = await key.bundle.load(key.name);
          final actual = await _rgba(Uint8List.sublistView(bytes));
          final dir = density == 1 ? '' : '$density.0x/';
          final expected = await _rgba(
            File('${fresh.path}/assets/brand/$dir$name.png').readAsBytesSync(),
          );
          expect(
            listEquals(
              Uint8List.sublistView(actual),
              Uint8List.sublistView(expected),
            ),
            isTrue,
            reason:
                '$name at ${density}x differs from its SVG; run tool/generate_brand.sh',
          );
          if (density == 1) {
            // Independently catch a blank render or a converter that substitutes
            // the same foreground for the light and dark source wordmarks.
            var hasWordmarkInk = false;
            for (var offset = 0; offset < actual.lengthInBytes; offset += 4) {
              if (actual.getUint32(offset) == opaqueInk) {
                hasWordmarkInk = true;
                break;
              }
            }
            expect(
              hasWordmarkInk,
              isTrue,
              reason: '$name is missing SVG ink #$ink',
            );
          }
        }
      });
    });
  }
}
