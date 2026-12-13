import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

void main() {
  test('Android excludes private files from legacy, cloud and device backups', () {
    const root = 'android/app/src/main';
    final manifest = File('$root/AndroidManifest.xml').readAsStringSync();
    final app = RegExp(r'<application\b[^>]*>').firstMatch(manifest)![0]!;
    expect(app, contains('android:allowBackup="false"'));
    expect(app, contains('android:fullBackupContent="@xml/backup_rules"'));
    expect(app, contains('android:dataExtractionRules="@xml/data_extraction_rules"'));
    for (final (resource, section) in [
      ('backup_rules', 'full-backup-content'),
      ('data_extraction_rules', 'cloud-backup'),
      ('data_extraction_rules', 'device-transfer'),
    ]) {
      final xml = File('$root/res/xml/$resource.xml').readAsStringSync()
          .replaceAll(RegExp('<!--.*?-->', dotAll: true), '');
      final rules = RegExp('<$section[^>]*>(.*?)</$section>', dotAll: true)
          .firstMatch(xml)![1]!;
      final excluded = RegExp(r'<exclude\b[^>]*>').allMatches(rules)
          .map((match) => match[0]!).where((tag) => tag.contains('path="."'));
      for (final domain in ['root', 'file', 'sharedpref', 'database']) {
        expect(excluded, contains(contains('domain="$domain"')), reason: section);
      }
    }
  });
}
