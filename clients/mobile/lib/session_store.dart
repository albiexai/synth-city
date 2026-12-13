import 'package:flutter/services.dart';

import 'factory_client.dart';

/// Opt-in credential source for a confirmed factory. A missing entry is
/// distinct from a locked device, corrupt ciphertext or unavailable Keystore.
final class SessionStore {
  const SessionStore();
  static const _channel = MethodChannel('synth_mobile/sessions');

  static Uri _key(Uri origin) {
    final key = FactoryClient.parseOrigin(origin.toString());
    if (!FactoryClient.allowsRead(key)) throw const FactoryReadException();
    return key;
  }

  Future<PhoneSession?> read(Uri origin) async {
    final key = _key(origin);
    final token = await _channel.invokeMethod<String>('read', {
      'origin': key.origin,
    });
    return token == null ? null : PhoneSession(key, token);
  }

  // Deliberately no separate destination parameter: a session cannot move.
  Future<void> write(PhoneSession session) => _channel.invokeMethod<void>(
    'write',
    {'origin': session.origin.origin, 'token': session.tokenFor(session.origin)},
  );

  Future<void> delete(Uri origin) => _channel.invokeMethod<void>('delete', {
    'origin': _key(origin).origin,
  });
}
