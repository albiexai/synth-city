import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'recent_controllers.dart';

class ControllerPicker extends StatefulWidget {
  const ControllerPicker({
    required this.current,
    required this.recents,
    this.onForget,
    this.showNamesFor,
    super.key,
  });

  final Uri current;
  final RecentControllers recents;
  final ValueChanged<Uri>? onForget;
  final bool Function(Uri)? showNamesFor;

  @override
  State<ControllerPicker> createState() => _ControllerPickerState();
}

class _ControllerPickerState extends State<ControllerPicker> {
  late final input = TextEditingController(text: widget.current.toString());
  final field = GlobalKey();
  String? error;

  @override
  void initState() {
    super.initState();
    widget.recents.load();
  }

  @override
  void dispose() {
    input.dispose();
    super.dispose();
  }

  void select(Uri origin) {
    final address = origin.toString();
    input.value = TextEditingValue(
      text: address,
      selection: TextSelection.collapsed(offset: address.length),
    );
    if (error != null) setState(() => error = null);
    FocusScope.of(context).unfocus();
    Scrollable.ensureVisible(field.currentContext!);
  }

  void submit() {
    try {
      final origin = FactoryClient.parseOrigin(input.text.trim());
      if (!FactoryClient.allowsRead(origin)) {
        setState(() => error = 'Use HTTPS for this factory.');
        return;
      }
      Navigator.pop(context, origin);
    } on FormatException {
      setState(
        () => error =
            'Enter a controller origin only, without credentials, path, query or fragment.',
      );
      Scrollable.ensureVisible(field.currentContext!);
    }
  }

  @override
  Widget build(BuildContext context) {
    final actions = [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('Cancel'),
      ),
      FilledButton(onPressed: submit, child: const Text('Connect')),
    ];
    // When the keyboard leaves little room, let the actions scroll too.
    final scrollActions =
        MediaQuery.sizeOf(context).height -
            MediaQuery.viewInsetsOf(context).bottom <
        180 + MediaQuery.textScalerOf(context).scale(64);
    return AlertDialog(
      insetPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
      scrollable: true,
      title: const Text('Change controller'),
      content: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          const Text(
            'Check the full HTTPS address before connecting. Sign-in gives this phone read-only access.',
          ),
          const SizedBox(height: 16),
          TextField(
            key: field,
            controller: input,
            keyboardType: TextInputType.url,
            textInputAction: TextInputAction.done,
            maxLines: null,
            autocorrect: false,
            enableSuggestions: false,
            enableIMEPersonalizedLearning: false,
            onChanged: (_) {
              if (error != null) setState(() => error = null);
            },
            decoration: InputDecoration(
              labelText: 'Controller origin',
              errorText: error,
              errorMaxLines: 8,
            ),
          ),
          ListenableBuilder(
            listenable: widget.recents,
            builder: (context, _) {
              final entries = widget.recents.entries;
              return Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  if (widget.recents.storageFailed)
                    Padding(
                      padding: const EdgeInsets.only(top: 16),
                      child: Semantics(
                        liveRegion: true,
                        child: const Text(
                          'Local history is unavailable. Changes may not be saved. You can still enter an address.',
                        ),
                      ),
                    ),
                  if (entries.isNotEmpty) ...[
                    const SizedBox(height: 24),
                    Text(
                      'Recent controllers',
                      style: Theme.of(context).textTheme.titleSmall,
                    ),
                    for (final entry in entries)
                      ListTile(
                        contentPadding: EdgeInsets.zero,
                        title: Text(widget.showNamesFor?.call(entry.origin) == false
                            ? entry.origin.host : entry.name ?? entry.origin.host),
                        subtitle: Text(
                          entry.origin.toString(),
                          textDirection: TextDirection.ltr,
                        ),
                        onTap: () => select(entry.origin),
                        trailing: IconButton(
                          tooltip: 'Forget ${entry.origin}',
                          icon: const Icon(Icons.close),
                          onPressed: () {
                            widget.onForget?.call(entry.origin);
                            widget.recents.forget(entry.origin);
                          },
                        ),
                      ),
                  ],
                ],
              );
            },
          ),
          if (scrollActions) ...[
            const SizedBox(height: 16),
            Wrap(alignment: WrapAlignment.end, spacing: 8, children: actions),
          ],
        ],
      ),
      actions: scrollActions ? null : actions,
    );
  }
}
