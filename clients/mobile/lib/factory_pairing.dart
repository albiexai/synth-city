import 'dart:io';

import 'package:flutter/services.dart';

import 'factory_client.dart';

const pairingChannel = MethodChannel('synth_mobile/pairing');

typedef FactoryAddress = ({Uri origin, String? instanceId});

const _invalid = FormatException(
  'Enter a host and optional port without credentials, path, query or fragment.',
);

/// Check the raw input before URI parsing can discard escapes or dot segments.
Future<FactoryAddress> parseFactoryAddress(
  String raw, {
  bool scanned = false,
}) async {
  String? id;
  var address = raw.trim();
  if (scanned) {
    const prefix = 'synth-city://factory?';
    const invalidCode = FormatException('Scan a Synth City factory QR code.');
    if (raw.length > 4096 || !raw.startsWith(prefix) || raw.contains('#')) {
      throw invalidCode;
    }
    final fields = <String, String>{};
    for (final part in raw.substring(prefix.length).split('&')) {
      final pair = part.split('=');
      if (pair.length != 2 ||
          !const {'url', 'id', 'v'}.contains(pair.first) ||
          fields.containsKey(pair.first)) {
        throw invalidCode;
      }
      fields[pair.first] = pair.last;
    }
    if (fields['v'] != '1') {
      throw const FormatException('This code needs version 1.');
    }
    id = FactoryClient.parseInstanceId(fields['id']);
    if (id == null) throw const FormatException('Invalid factory ID.');
    try {
      address = Uri.decodeComponent(fields['url'] ?? '');
    } on ArgumentError {
      throw _invalid;
    } on FormatException {
      throw _invalid;
    }
  }
  if (address.length > 1024 ||
      RegExp(r'[\s\p{C}]', unicode: true).hasMatch(address)) {
    throw _invalid;
  }
  final parts = RegExp(
    r'^(https?)://(\[[0-9a-f:.]+\]|[^:/\\?#@%\[\]]+)(:[0-9]+)?$',
    caseSensitive: false,
  ).firstMatch(address);
  if (parts == null) throw _invalid;
  final scheme = parts[1]!.toLowerCase();
  var host = parts[2]!;
  if (!host.startsWith('[')) {
    if (host.codeUnits.any((unit) => unit > 127) ||
        host.toLowerCase().contains('xn--')) {
      host = await pairingChannel.invokeMethod<String>('asciiHost', host) ?? '';
    }
    final label = RegExp(
      r'^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$',
      caseSensitive: false,
    );
    if (host.length > 253 ||
        !host.split('.').every(label.hasMatch) ||
        (RegExp(r'^[0-9.]+$').hasMatch(host) &&
            InternetAddress.tryParse(host)?.address != host)) {
      throw _invalid;
    }
  }
  final origin = FactoryClient.parseOrigin('$scheme://$host${parts[3] ?? ''}');
  if (!FactoryClient.allowsRead(origin) || (scanned && scheme != 'https')) {
    throw const FormatException('Use HTTPS for this factory.');
  }
  return (origin: origin, instanceId: id);
}
