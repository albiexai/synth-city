import 'dart:convert';
import 'dart:io';
import 'dart:typed_data' as data;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart' show FontLoader;
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';

// Fixed local wall time also keeps the Work list's local timestamp identical
// when the golden is compared outside the machine that produced it.
final _now = DateTime(2026, 12, 4, 10, 15);

final class _Seed implements FactoryTransport {
  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
    final snapshot = switch (uri.path) {
      '/api/v1/factory/overview' => fixture('overview', 'normal'),
      '/api/v1/factory/work-items' => fixture('work-items', 'first_page'),
      _ => throw StateError('Unexpected read: $uri'),
    };
    snapshot['generated_at'] = _now.toUtc().toIso8601String();
    return ok(snapshot);
  }

  @override
  void close() {}
}

// Use Android's typeface rather than Ahem boxes. These files already ship in
// the Flutter SDK; no host fonts, font downloads or application assets added.
Future<void> _loadSdkFonts() async {
  final config = File('.dart_tool/package_config.json');
  final packages = jsonDecode(await config.readAsString())['packages'] as List;
  final flutter = packages.singleWhere((p) => p['name'] == 'flutter');
  final root = config.absolute.uri.resolve('${flutter['rootUri']}/');
  final fonts = root.resolve('../../bin/cache/artifacts/material_fonts/');
  for (final (family, files) in [
    ('Roboto', ['Roboto-Regular.ttf', 'Roboto-Medium.ttf', 'Roboto-Bold.ttf']),
    ('MaterialIcons', ['MaterialIcons-Regular.otf']),
  ]) {
    final loader = FontLoader(family);
    for (final file in files) {
      loader.addFont(
        File.fromUri(
          fonts.resolve(file),
        ).readAsBytes().then(data.ByteData.sublistView),
      );
    }
    await loader.load();
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(_loadSdkFonts);

  for (final mode in Brightness.values) {
    for (final screen in ['overview', 'work']) {
      testWidgets(
        '$screen at phone width in ${mode.name}',
        (t) async {
          t.view.devicePixelRatio = 1;
          t.view.physicalSize = const Size(390, 844);
          t.platformDispatcher.platformBrightnessTestValue = mode;
          addTearDown(t.view.reset);
          addTearDown(t.platformDispatcher.clearPlatformBrightnessTestValue);

          // Decode before mounting the app, outside the fake widget clock.
          // Otherwise an image can still be blank after pumpAndSettle.
          const warmup = SizedBox.shrink();
          await t.pumpWidget(warmup);
          final suffix = mode == Brightness.dark ? '-dark' : '';
          await t.runAsync(
            () => precacheImage(
              AssetImage('assets/brand/albiex-logo-compact$suffix.png'),
              t.element(find.byWidget(warmup)),
            ),
          );

          const frame = ValueKey('golden-frame');
          await t.pumpWidget(
            RepaintBoundary(
              key: frame,
              child: SynthMobile(
                client: FactoryClient(transport: _Seed(), now: () => _now),
              ),
            ),
          );
          await t.pumpAndSettle();
          if (screen == 'work') {
            await t.tap(find.byKey(const ValueKey('nav-work')));
            await t.pumpAndSettle();
            expect(find.byType(ListTile), findsWidgets);
          } else {
            expect(find.text('Live'), findsOneWidget);
            expect(t.widget<RawImage>(find.byType(RawImage)).image, isNotNull);
          }
          await expectLater(
            find.byKey(frame),
            matchesGoldenFile('goldens/${screen}_${mode.name}.png'),
          );
        },
        variant: TargetPlatformVariant.only(TargetPlatform.android),
      );
    }
  }
}
