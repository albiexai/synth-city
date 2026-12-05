import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';

import 'overview_campaign_fixture.dart';

class _Delayed implements FactoryTransport {
  final pending = <Completer<FactoryResponse>>[];
  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) {
    if (uri.path == campaignListPath) {
      return Future.value(liveCampaignPage(const []));
    }
    if (uri.path == '/api/v1/status') {
      return Future.value(const FactoryResponse(404, []));
    }
    final completer = Completer<FactoryResponse>();
    pending.add(completer);
    return completer.future;
  }

  @override
  void close() {}
}

void main() {
  test(
    'failed refresh cannot advance last success, origin switch drops data before its first reply',
    () async {
      final transport = _Delayed();
      final firstSuccess = DateTime.utc(2025, 6, 8);
      var now = firstSuccess;
      final controller = OverviewController(
        FactoryClient(transport: transport),
        Uri.https('one.invalid'),
        clock: () => now,
      );
      addTearDown(controller.dispose);
      Future<void> reply(int status, [Map<String, dynamic>? body]) async {
        // Allow the async credential source to resolve before the transport call.
        await Future<void>.delayed(Duration.zero);
        transport.pending.last.complete(
          FactoryResponse(status, utf8.encode(jsonEncode(body))),
        );
      }

      final loading = controller.refresh();
      await reply(200, {
        'schema_version': 1,
        'generated_at': '2025-06-07T10:00:00Z',
        'counts': {
          'total': 4,
          'attention': 4,
          'queued': 0,
          'active': 0,
          'review': 0,
          'unknown': 0,
          'finished': 0,
        },
      });
      await loading;
      expect(controller.lastRead, firstSuccess);
      final cached = controller.observation;
      now = now.add(const Duration(hours: 4));
      final retry = controller.refresh();
      await reply(503);
      await retry;
      expect(controller.lastRead, firstSuccess);
      expect(controller.observation, same(cached));
      controller.selectOrigin(Uri.https('two.invalid'));
      expect(controller.status, OverviewStatus.loading);
      expect(controller.observation, isNull);
      expect(controller.lastRead, isNull);
      final switching = controller.refresh();
      await reply(401);
      await switching;
      expect(controller.status, OverviewStatus.signInRequired);
      await controller.refresh();
      expect(transport.pending, hasLength(3));
    },
  );
}
