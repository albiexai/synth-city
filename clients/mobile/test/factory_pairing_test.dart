import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_pairing.dart';

const id = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';

String code(String url) =>
    'synth-city://factory?url=${Uri.encodeComponent(url)}&id=$id&v=1';

void main() {
  final messenger =
      TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
  test('typed and scanned origins use the same ASCII host and port', () async {
    messenger.setMockMethodCallHandler(pairingChannel, (call) async {
      expect(call.method, 'asciiHost');
      return call.arguments == 'bücher.example'
          ? 'xn--bcher-kva.example'
          : null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(pairingChannel, null));
    const input = 'https://bücher.example:9443';
    final typed = await parseFactoryAddress(input);
    final scanned = await parseFactoryAddress(code(input), scanned: true);
    expect(scanned.origin.origin, 'https://xn--bcher-kva.example:9443');
    expect(scanned.origin, typed.origin);
    expect(scanned.instanceId, id);
    expect(typed.instanceId, isNull);
    expect(
      (await parseFactoryAddress('HTTPS://Lab.Example:443')).origin.origin,
      'https://lab.example',
    );
    expect(
      (await parseFactoryAddress('https://[::1]:9443')).origin.origin,
      'https://[::1]:9443',
    );
    await expectLater(
      parseFactoryAddress('https://xn--broken.example'),
      throwsFormatException,
    );
  });

  test(
    'both inputs reject ambiguous destinations before URI normalization',
    () async {
      for (final raw in [
        '',
        'host',
        'http://example.org',
        'https://x/',
        'https://x/a/..',
        'https://user@x',
        'https://@x',
        'https://x?',
        'https://x#',
        'https://x/?y',
        'https://x#frag',
        'https://x%2Fy',
        'https://a\\b',
        'https://a b',
        'https://a\nb',
        'https://x:',
        'https://x:0',
        'https://x:65536',
        'https://-a.b',
        'https://a..b',
        'https://999.1.1.1',
        'https://[not-an-ip]',
        'https://[123]',
        'https://127.1',
      ]) {
        await expectLater(
          parseFactoryAddress(raw),
          throwsFormatException,
          reason: raw,
        );
        await expectLater(
          parseFactoryAddress(code(raw), scanned: true),
          throwsFormatException,
          reason: raw,
        );
      }
      const debug = 'http://127.0.0.1:18765';
      expect((await parseFactoryAddress(debug)).origin.origin, debug);
      await expectLater(
        parseFactoryAddress(code(debug), scanned: true),
        throwsFormatException,
      );
    },
  );

  test(
    'only one complete version 1 factory code with a valid ID is accepted',
    () async {
      final valid = code('https://home.example');
      for (final raw in [
        'https://home.example',
        '$valid#',
        '$valid&v=1',
        '$valid&id=$id',
        '$valid&url=https://other.example',
        '$valid&extra=x',
        '$valid&',
        valid.replaceFirst('factory?', 'other?'),
        valid.replaceFirst('factory?', 'factory/?'),
        valid.replaceFirst('v=1', 'v=2'),
        valid.replaceFirst('&v=1', ''),
        valid.replaceFirst(id, 'bad-id'),
        valid.replaceFirst('&id=$id', ''),
        valid.replaceFirst('%3A', '%ZZ'),
        valid.replaceFirst('%3A', '%FF'),
        valid.replaceFirst('url=', 'url=%20'),
        valid.replaceFirst('url=', 'url=x='),
      ]) {
        await expectLater(
          parseFactoryAddress(raw, scanned: true),
          throwsFormatException,
        );
      }
      await expectLater(parseFactoryAddress(valid), throwsFormatException);
    },
  );
}
