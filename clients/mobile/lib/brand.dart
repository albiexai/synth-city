import 'package:flutter/material.dart';

import 'app_version.g.dart';

class CompactLogo extends StatelessWidget {
  const CompactLogo({super.key, this.width = 168});

  final double width;

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    return Image.asset(
      'assets/brand/albiex-logo-compact${dark ? '-dark' : ''}.png',
      width: width,
      height: width * 51 / 224,
      fit: BoxFit.contain,
      semanticLabel: 'Albiex Synth City',
    );
  }
}

class AboutScreen extends StatelessWidget {
  const AboutScreen({required this.origin, super.key});

  final Uri origin;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final text = theme.textTheme;
    return Scaffold(
      appBar: AppBar(title: const Text('About')),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const CompactLogo(width: 224),
              const SizedBox(height: 32),
              Text('Read-only prototype', style: text.headlineSmall),
              const SizedBox(height: 8),
              Text(
                'View work, teams and campaigns without changing controller data.',
                style: text.bodyLarge,
              ),
              const SizedBox(height: 24),
              const Divider(),
              const SizedBox(height: 16),
              Text('Version $appVersion', style: text.bodyLarge),
              const SizedBox(height: 24),
              Text('Connected controller', style: text.titleMedium),
              const SizedBox(height: 4),
              Text(origin.origin, style: text.bodyLarge),
            ],
          ),
        ),
      ),
    );
  }
}
