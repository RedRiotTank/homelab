<?php

/**
 * Nextcloud preview configuration.
 *
 * Mounted read-only into /var/www/html/config/previews.config.php.
 * `enabledPreviewProviders` replaces Nextcloud's default provider list, so the
 * defaults are kept here alongside the Movie provider for video thumbnails.
 */
$CONFIG = [
    'enabledPreviewProviders' => [
        'OC\Preview\PNG',
        'OC\Preview\JPEG',
        'OC\Preview\GIF',
        'OC\Preview\BMP',
        'OC\Preview\XBitmap',
        'OC\Preview\Krita',
        'OC\Preview\WebP',
        'OC\Preview\MarkDown',
        'OC\Preview\TXT',
        'OC\Preview\OpenDocument',
        'OC\Preview\Movie',
    ],
    'preview_ffmpeg_path' => '/usr/bin/ffmpeg',
    'preview_ffprobe_path' => '/usr/bin/ffprobe',
];
