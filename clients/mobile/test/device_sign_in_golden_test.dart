import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/device_sign_in.dart';
import 'package:synth_mobile/factory_client.dart';

import 'device_sign_in_fixture.dart';
import 'golden_fonts.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(loadSdkFonts);

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets(
        'device sign-in at phone width, ${scale}x text in ${mode.name}',
        (t) async {
          t.view.devicePixelRatio = 1;
          t.view.physicalSize = const Size(390, 844);
          t.platformDispatcher.textScaleFactorTestValue = scale;
          addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
          addTearDown(t.view.reset);

          const warmup = SizedBox.shrink();
          await t.pumpWidget(warmup);
          final context = t.element(find.byWidget(warmup));
          await t.runAsync(
            () => precacheImage(
              const AssetImage('assets/brand/synth_city_mark.png'),
              context,
            ),
          );

          final client = FactoryClient(
            transport: DeviceTransport(),
            now: t.binding.clock.now,
          );
          addTearDown(client.close);
          const frame = ValueKey('device-frame');
          await t.pumpWidget(
            RepaintBoundary(
              key: frame,
              child: MaterialApp(
                debugShowCheckedModeBanner: false,
                theme: blueHourTheme(mode),
                home: DeviceSignIn(
                  client: client,
                  origin: deviceOrigin,
                  onSession: (_) async => fail('Unexpected approval'),
                  changeController: () => fail('Unexpected controller change'),
                ),
              ),
            ),
          );
          await t.pumpAndSettle();
          expect(t.widget<RawImage>(find.byType(RawImage)).image, isNotNull);
          final suffix = scale == 1 ? '' : '_200pct';
          Future<void> capture(String state) => expectLater(
            find.byKey(frame),
            matchesGoldenFile(
              'goldens/device_${state}_${mode.name}$suffix.png',
            ),
          );
          expect(find.text('Sign in needed'), findsOneWidget);
          await capture('ready');
          await t.ensureVisible(find.text('Read only'));
          await t.pumpAndSettle();
          await t.tap(find.text('Read only').hitTestable());
          await t.pumpAndSettle();
          expect(find.text(fakeCode), findsOneWidget);
          expect(find.text(deviceOrigin.origin), findsOneWidget);
          await capture('approval');
          await t.ensureVisible(find.text('Copy code and open GitHub'));
          await t.pumpAndSettle();
          expect(
            find.text('Copy code and open GitHub').hitTestable(),
            findsOneWidget,
          );
          t.binding.defaultBinaryMessenger.setMockMethodCallHandler(
            const MethodChannel('synth_mobile/github'),
            (_) async => true,
          );
          await t.ensureVisible(find.text('Copy code'));
          await t.pumpAndSettle();
          await t.tap(find.text('Copy code').hitTestable());
          await t.pumpAndSettle();
          expect(find.text('Code copied.'), findsOneWidget);
          await capture('copied');
          await t.pumpWidget(const SizedBox.shrink());
        },
        variant: TargetPlatformVariant.only(TargetPlatform.android),
      );
    }
  }
}
