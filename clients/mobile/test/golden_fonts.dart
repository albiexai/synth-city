import 'dart:convert';
import 'dart:io';
import 'dart:typed_data' as data;

import 'package:flutter/services.dart' show FontLoader;

// Use Android's typeface rather than Ahem boxes. These files already ship in
// the Flutter SDK; no host fonts, font downloads or application assets added.
Future<void> loadSdkFonts() async {
  final config = File('.dart_tool/package_config.json');
  final packages = jsonDecode(await config.readAsString())['packages'] as List;
  final flutter = packages.singleWhere((p) => p['name'] == 'flutter');
  final root = config.absolute.uri.resolve('${flutter['rootUri']}/');
  final fonts = root.resolve('../../bin/cache/artifacts/material_fonts/');
  const mono = '../../dart-sdk/bin/resources/devtools/assets/fonts/Roboto_Mono';
  for (final (family, files) in [
    ('Roboto', ['Roboto-Regular.ttf', 'Roboto-Medium.ttf', 'Roboto-Bold.ttf']),
    ('MaterialIcons', ['MaterialIcons-Regular.otf']),
    (
      'monospace',
      ['$mono/RobotoMono-Regular.ttf', '$mono/RobotoMono-Medium.ttf'],
    ),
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
