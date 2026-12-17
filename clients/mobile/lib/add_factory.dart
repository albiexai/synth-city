import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'factory_client.dart';
import 'factory_pairing.dart';
import 'recent_controllers.dart';

typedef FactoryAddition = ({
  Uri origin,
  FactoryAuthStatus status,
  Uri? previous,
});

class AddFactory extends StatefulWidget {
  const AddFactory({
    super.key,
    required this.client,
    required this.recents,
    required this.verifiedName,
  });

  final FactoryClient client;
  final RecentControllers recents;
  final String? Function(Uri) verifiedName;

  @override
  State<AddFactory> createState() => _AddFactoryState();
}

class _AddFactoryState extends State<AddFactory> {
  final input = TextEditingController();
  int generation = 0;
  bool scanning = false, checking = false;
  String? notice;
  FactoryAddition? candidate;

  @override
  void dispose() {
    input.dispose();
    super.dispose();
  }

  bool _current(int attempt) =>
      mounted &&
      generation == attempt &&
      ModalRoute.isCurrentOf(context) == true;

  void _edit() => setState(() {
    generation++;
    scanning = checking = false;
    notice = null;
    candidate = null;
  });

  void _stop(int attempt, String? message) {
    if (!_current(attempt)) return;
    setState(() {
      scanning = checking = false;
      notice = message;
    });
  }

  Future<void> _scan() async {
    final attempt = ++generation;
    setState(() {
      scanning = true;
      notice = null;
    });
    try {
      final ready = await pairingChannel.invokeMethod<bool>('prepare');
      if (!_current(attempt)) return;
      if (ready != true) {
        _stop(
          attempt,
          'The scanner is downloading. Type the address or try again later.',
        );
        return;
      }
      final code = await pairingChannel.invokeMethod<String>('scan');
      if (!_current(attempt)) return;
      if (code == null) {
        _stop(attempt, null);
      } else {
        await _check(code, scanned: true);
      }
    } on Exception {
      _stop(attempt, 'Scanner unavailable. Type the factory address.');
    }
  }

  Future<void> _check(String raw, {bool scanned = false}) async {
    final attempt = ++generation;
    FocusScope.of(context).unfocus();
    setState(() {
      scanning = false;
      checking = true;
      notice = null;
    });
    try {
      final address = await parseFactoryAddress(raw, scanned: scanned);
      if (!_current(attempt)) return;
      final origin = address.origin;
      final recents = widget.recents;
      if (recents.entries.any((e) => e.origin == origin)) {
        _stop(attempt, 'This address is already in Factories.');
        return;
      }
      final FactoryAuthStatus? response;
      try {
        response = await widget.client.authStatus(origin);
      } on FormatException {
        _stop(attempt, 'The factory did not report a valid sign-in status.');
        return;
      }
      if (!_current(attempt)) return;
      final status = response;
      if (status == null) {
        _stop(attempt, 'This factory needs Synth City 4.5 or later.');
        return;
      }
      if (!status.enabled && origin.scheme != 'http') {
        _stop(
          attempt,
          'This factory has sign-in off. The app connects only to factories with sign-in.',
        );
        return;
      }
      if (address.instanceId != null &&
          address.instanceId != status.instanceId) {
        _stop(attempt, 'This is not the factory the code described.');
        return;
      }
      if (recents.oldestIfFull?.instanceId == status.instanceId) {
        _stop(
          attempt,
          'The list is full. Remove another factory to keep the old address.',
        );
        return;
      }
      final previous = recents.entries
          .where((e) => e.instanceId == status.instanceId)
          .firstOrNull;
      setState(() {
        candidate = (
          origin: origin,
          status: status,
          previous: previous?.origin,
        );
        checking = false;
      });
    } on FormatException catch (error) {
      _stop(attempt, error.message);
    } on FactoryRateLimited {
      _stop(attempt, 'Rate limited. Try again later.');
    } on PlatformException {
      _stop(attempt, 'Cannot check this host name.');
    } on FactoryReadException {
      _stop(
        attempt,
        'Cannot read the sign-in status. Check the address and connection.',
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final next = candidate;
    final theme = Theme.of(context);
    return AlertDialog(
      insetPadding: const EdgeInsets.symmetric(horizontal: 20, vertical: 24),
      scrollable: true,
      title: Text(next == null ? 'Add factory' : 'Add this factory?'),
      content: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (next == null) ...[
            const Text(
              'Scan the code in Installation or type the HTTPS address.',
            ),
            const SizedBox(height: 16),
            OutlinedButton.icon(
              onPressed: scanning || checking ? null : _scan,
              icon: const Icon(Icons.qr_code_scanner),
              label: Text(scanning ? 'Preparing scanner…' : 'Scan QR code'),
            ),
            const SizedBox(height: 20),
            TextField(
              controller: input,
              keyboardType: TextInputType.url,
              textInputAction: TextInputAction.done,
              textDirection: TextDirection.ltr,
              maxLines: null,
              autocorrect: false,
              enableSuggestions: false,
              enableIMEPersonalizedLearning: false,
              onChanged: (_) => _edit(),
              onSubmitted: (value) {
                if (!checking) _check(value);
              },
              decoration: const InputDecoration(labelText: 'Factory address'),
            ),
            if (notice case final message?) ...[
              const SizedBox(height: 12),
              Semantics(liveRegion: true, child: Text(message)),
            ],
          ] else ...[
            if (next.previous case final old?)
              Text(
                'This looks like ${widget.verifiedName(old) ?? old.origin} at a new address.',
              )
            else
              const Text('Check the full address before you add it.'),
            const SizedBox(height: 12),
            Text(
              next.origin.origin,
              textDirection: TextDirection.ltr,
              style: theme.textTheme.titleMedium,
            ),
            if (next.previous != null) ...[
              const SizedBox(height: 12),
              const Text(
                'The new address stays signed out. You can remove the old address next.',
              ),
            ],
            if (next.status.enabled && !next.status.deviceFlow) ...[
              const SizedBox(height: 12),
              const Text('Sign-in from a phone is not enabled'),
            ],
            if (widget.recents.oldestIfFull case final oldest?) ...[
              const SizedBox(height: 12),
              Text(
                'The list is full. Adding this address removes ${oldest.origin.origin} and its session.',
              ),
            ],
          ],
          const SizedBox(height: 20),
          Wrap(
            alignment: WrapAlignment.end,
            spacing: 8,
            runSpacing: 8,
            children: [
              TextButton(
                onPressed: () => Navigator.pop(context),
                child: const Text('Cancel'),
              ),
              if (next == null)
                FilledButton(
                  onPressed: checking ? null : () => _check(input.text),
                  child: Text(checking ? 'Checking…' : 'Check address'),
                )
              else
                FilledButton(
                  onPressed: () => Navigator.pop(context, next),
                  child: const Text('Add'),
                ),
            ],
          ),
        ],
      ),
    );
  }
}
