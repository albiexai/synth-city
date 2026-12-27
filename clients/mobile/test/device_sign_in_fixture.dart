import 'dart:async';

import 'package:synth_mobile/factory_client.dart';

import 'factory_fixture.dart';

final deviceOrigin = Uri.parse('https://atlas.example.invalid:8443');
const fakeCode = 'TEST-1234';
const _handle = 'synthetic-only-device-handle';

FactoryResponse deviceStart([Map<String, Object?> overrides = const {}]) => ok({
  'handle': _handle,
  'user_code': fakeCode,
  'verification_uri': 'https://other.invalid/device',
  'interval': 5,
  'expires_in': 900,
  ...overrides,
});

// Keep only request counts and a contract check. Do not retain or print wire
// bodies, headers or query strings, even on a failed assertion.
final class DeviceTransport implements FactoryTransport {
  DeviceTransport({this.start, this.poll});

  FutureOr<FactoryResponse> Function()? start, poll;
  int starts = 0, polls = 0;
  bool valid = true;
  Set<String> startKeys = {};
  Object? asked;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    if (session != null) valid = false;
    if (uri == deviceOrigin.resolve(AuthPost.start.path)) {
      starts++;
      startKeys = {...?post?.keys};
      asked = post?['supervisor_control'];
      if (post?['client'] != 'mobile') valid = false;
      return start?.call() ?? deviceStart();
    }
    if (uri == deviceOrigin.resolve(AuthPost.poll.path)) {
      polls++;
      if (post?.length != 1 || post?['handle'] != _handle) valid = false;
      return poll?.call() ??
          FactoryResponse(202, '{"status":"pending"}'.codeUnits);
    }
    valid = false;
    return const FactoryResponse(404, []);
  }

  @override
  void close() {}
}
