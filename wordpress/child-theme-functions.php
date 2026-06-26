<?php
/**
 * XStore child theme — Colección Alexandra product blocks.
 *
 * Copy this file’s CONTENTS into your active child theme’s `functions.php`,
 * or require this file from there, e.g. require get_stylesheet_directory() . '/ca-store-customizations.php';
 *
 * @package Child_Theme
 */

if (!defined('ABSPATH')) {
    exit;
}

// Enqueue child styles (keep your existing code).
add_action('wp_enqueue_scripts', 'theme_enqueue_styles', 1001);
function theme_enqueue_styles() {
    if (function_exists('etheme_child_styles')) {
        etheme_child_styles();
    }
}

// Force Product Add-Ons Ultimate to display in XStore.
add_action('etheme_woocommerce_template_single_add_to_cart', function () {
    if (function_exists('pewc_display_product_extras')) {
        pewc_display_product_extras();
    }
});

/**
 * Product Add-Ons Ultimate (Plugin Republic): all accordion panels closed on load.
 *
 * Accordion layout uses jQuery UI (.ui-accordion). Theme code must run AFTER PEWC’s scripts — we register
 * a dummy script that depends on PEWC’s handle when found.
 *
 * In WP Admin: Product → Product data → Product Add-Ons → set “Display groups as” to Accordion (not Standard).
 */
add_filter('pewc_filter_initial_accordion_states', 'ca_pewc_filter_initial_accordion_all_closed', 99999);
function ca_pewc_filter_initial_accordion_all_closed($states) {
    if (is_array($states)) {
        return array_fill_keys(array_keys($states), false);
    }
    if ($states === true) {
        return false;
    }
    return $states;
}

/**
 * Registered handles to load after (first match wins), then auto-detect any handle containing pewc/wcaouau/product-extras.
 *
 * @return string[]
 */
function ca_pewc_frontend_script_dependencies() {
    $deps = ['jquery'];
    foreach (
        [
            'pewc-main',
            'pewc-scripts',
            'pewc-public',
            'pewc-frontend',
            'pewc_script',
            'product-extras-for-woocommerce',
            'product_extras_for_woocommerce',
            'wcaouau-public',
            'wcaouau_scripts',
            'pewc-multi-step',
        ] as $handle
    ) {
        if (wp_script_is($handle, 'registered')) {
            $deps[] = $handle;
            return $deps;
        }
    }
    global $wp_scripts;
    if ($wp_scripts instanceof WP_Scripts) {
        foreach (array_keys($wp_scripts->registered) as $handle) {
            if (!is_string($handle)) {
                continue;
            }
            $h = strtolower($handle);
            if (strpos($h, 'pewc') !== false || strpos($h, 'wcaouau') !== false || strpos($h, 'product-extras') !== false) {
                $deps[] = $handle;
                return $deps;
            }
        }
    }
    return $deps;
}

add_action('wp_enqueue_scripts', 'ca_pewc_enqueue_accordion_collapse_script', 200);
function ca_pewc_enqueue_accordion_collapse_script() {
    if (!function_exists('is_product') || !is_product()) {
        return;
    }
    $deps = ca_pewc_frontend_script_dependencies();
    wp_register_script('ca-pewc-collapse-accordions', '', $deps, null, true);
    wp_enqueue_script('ca-pewc-collapse-accordions');
    $js = <<<'JS'
(function ($) {
  function caClosePewcUiAccordions() {
    if (!$ || !$.fn || !$.fn.accordion) {
      return;
    }
    var roots = '#pewc_product_form, #pewc-product-form, form.cart, .pewc-main-wrapper, .pewc-product-form-groups';
    $('.ui-accordion').each(function () {
      var $acc = $(this);
      if (!$acc.closest(roots).length) {
        return;
      }
      try {
        $acc.accordion('option', 'collapsible', true);
        $acc.accordion('option', 'heightStyle', 'content');
        $acc.accordion('option', 'active', false);
        $acc.accordion('refresh');
      } catch (e) {}
    });
  }
  $(function () {
    caClosePewcUiAccordions();
    $(document.body).on('pewc_initialise_product_page', function () {
      setTimeout(caClosePewcUiAccordions, 0);
      setTimeout(caClosePewcUiAccordions, 250);
    });
  });
})(jQuery);
JS;
    wp_add_inline_script('ca-pewc-collapse-accordions', $js);
}

/**
 * Designer string for the product byline (meta from uploader, else visible attribute).
 *
 * @param WC_Product|null $product
 * @return string
 */
function ca_get_product_designer_name_for_byline($product) {
    if (!$product || !is_a($product, 'WC_Product')) {
        return '';
    }
    $name = $product->get_meta('ca_designer_name');
    $name = is_string($name) ? trim(wp_strip_all_tags($name)) : '';
    if ($name === '' && method_exists($product, 'get_attribute')) {
        foreach (['pa_designer', 'designer', 'Designer'] as $attr_key) {
            $attr = $product->get_attribute($attr_key);
            if (is_string($attr) && trim($attr) !== '') {
                $name = trim(wp_strip_all_tags($attr));
                break;
            }
        }
    }
    return $name;
}

/**
 * Display text for the "By …" line (plain string, safe for JSON/echo).
 *
 * @param string $name
 * @return string
 */
function ca_format_designer_byline_display($name) {
    $name = trim(wp_strip_all_tags((string) $name));
    if ($name === '') {
        return '';
    }
    return preg_match('/^(by|par|por)\s+/iu', $name) ? $name : ('By ' . $name);
}

/**
 * Elementor / XStore often output the title outside the normal Woo hook chain, so PHP actions
 * never place markup next to the visible <h1>. Inject after the title in the footer (with retries).
 */
function ca_single_product_designer_byline_inject_script() {
    if (!function_exists('is_product') || !is_product()) {
        return;
    }
    $product = wc_get_product();
    if (!$product) {
        return;
    }
    $display = ca_format_designer_byline_display(ca_get_product_designer_name_for_byline($product));
    if ($display === '') {
        return;
    }
    $json = wp_json_encode($display, JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT);
    ?>
<script>
(function () {
  var text = <?php echo $json; ?>;
  if (!text || typeof document === 'undefined') {
    return;
  }
  function findTitleEl() {
    return (
      document.querySelector('body.single-product div.product h1.product_title.entry-title') ||
      document.querySelector('body.single-product div.product h1.product_title') ||
      document.querySelector('body.single-product div.product .summary h1.entry-title') ||
      document.querySelector('body.single-product .product_title.entry-title') ||
      document.querySelector('body.single-product h1.product_title') ||
      document.querySelector('body.single-product div.product .summary h1') ||
      document.querySelector('.elementor-widget-wc-product-title h1.product_title') ||
      document.querySelector('.elementor-widget-wc-product-title h1') ||
      document.querySelector('div.product.type-product h1.entry-title')
    );
  }
  function place() {
    var title = findTitleEl();
    if (!title || !title.parentNode) {
      return false;
    }
    var next = title.nextElementSibling;
    if (next && next.classList && next.classList.contains('ca-product-designer-byline')) {
      if (next.textContent !== text) {
        next.textContent = text;
      }
      return true;
    }
    document.querySelectorAll('.ca-product-designer-byline').forEach(function (el) {
      el.remove();
    });
    var p = document.createElement('p');
    p.className = 'ca-product-designer-byline';
    p.textContent = text;
    title.insertAdjacentElement('afterend', p);
    return true;
  }
  function run() {
    place();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', run);
  } else {
    run();
  }
  window.addEventListener('load', function () {
    setTimeout(run, 50);
    setTimeout(run, 300);
  });
})();
</script>
<?php
}

add_action('wp_footer', 'ca_single_product_designer_byline_inject_script', 99);

/**
 * Read product meta as a JSON array (Uploader stores JSON strings).
 *
 * @param int    $product_id
 * @param string $key
 * @return array<int|string, mixed>
 */
function ca_get_product_meta_json($product_id, $key) {
    $raw = get_post_meta($product_id, $key, true);

    if ($raw === '' || $raw === null) {
        return [];
    }
    if (is_array($raw)) {
        return $raw;
    }

    $data = json_decode((string) $raw, true);
    return is_array($data) ? $data : [];
}

/**
 * Related products: prefer resolved IDs from uploader pass 2, else resolve SKUs (pass 1 meta).
 *
 * @param int    $product_id
 * @param string $ids_meta   e.g. ca_versions_product_ids
 * @param string $skus_meta  e.g. ca_versions_skus
 * @return int[]
 */
function ca_get_related_product_ids_from_meta($product_id, $ids_meta, $skus_meta) {
    $ids = ca_get_product_meta_json($product_id, $ids_meta);
    $ids = array_values(array_unique(array_filter(array_map('intval', $ids))));
    if (!empty($ids)) {
        return $ids;
    }

    $skus = ca_get_product_meta_json($product_id, $skus_meta);
    if (empty($skus)) {
        return [];
    }

    $out = [];
    foreach ($skus as $sku) {
        if (!is_string($sku) && !is_numeric($sku)) {
            continue;
        }
        $sku = strtoupper(trim((string) $sku));
        if ($sku === '') {
            continue;
        }
        if (function_exists('wc_get_product_id_by_sku')) {
            $rid = (int) wc_get_product_id_by_sku($sku);
            if ($rid > 0) {
                $out[] = $rid;
            }
        }
    }

    return array_values(array_unique($out));
}

/**
 * @param string   $title
 * @param int[]    $product_ids
 * @return string
 */
function ca_render_product_cards($title, $product_ids) {

    if (!is_array($product_ids) || empty($product_ids)) {
        return '';
    }

    $html  = '<div class="ca-block ca-related">';
    $html .= '<h3 class="ca-title">' . esc_html($title) . '</h3>';
    $html .= '<div class="ca-grid">';

    foreach ($product_ids as $pid) {

        $pid = (int) $pid;
        if ($pid <= 0) {
            continue;
        }

        $p = wc_get_product($pid);
        if (!$p) {
            continue;
        }

        $permalink = get_permalink($pid);
        $name = $p->get_name();
        $img = $p->get_image('woocommerce_thumbnail');

        $html .= '<div class="ca-card">';
        $html .= '<a class="ca-card-link" href="' . esc_url($permalink) . '">';
        $html .= '<div class="ca-card-img">' . $img . '</div>';
        $html .= '<div class="ca-card-title">' . esc_html($name) . '</div>';
        $html .= '</a>';
        $html .= '</div>';
    }

    $html .= '</div></div>';

    return $html;
}

/**
 * Format ca_dimensions_text: use a real <ul> when every line is a CA-style bullet (- Width: …).
 *
 * @param string $text
 * @return string
 */
function ca_format_dimensions_text_html($text) {
    $text = str_replace(["\r\n", "\r"], "\n", (string) $text);
    $text = trim($text);
    if ($text === '') {
        return '';
    }

    $lines = array_values(array_filter(array_map('trim', preg_split('/\n+/', $text)), static function ($l) {
        return $l !== '';
    }));

    if (empty($lines)) {
        return '';
    }

    $all_bullets = true;
    foreach ($lines as $line) {
        if (!preg_match('/^(-|–|—)\s+/u', $line)) {
            $all_bullets = false;
            break;
        }
    }

    if ($all_bullets) {
        $html = '<ul class="ca-dimensions-bullets">';
        foreach ($lines as $line) {
            $inner = preg_replace('/^(-|–|—)\s+/u', '', $line);
            $html .= '<li>' . esc_html($inner) . '</li>';
        }
        return $html . '</ul>';
    }

    return wp_kses_post(wpautop($text));
}

// ---------- Designer ----------
add_shortcode('ca_designer', function ($atts) {

    if (!function_exists('is_product') || !is_product()) {
        return '';
    }

    $product_id = (int) get_the_ID();

    $name = get_post_meta($product_id, 'ca_designer_name', true);
    $bio  = get_post_meta($product_id, 'ca_designer_bio', true);

    $img_id  = (int) get_post_meta($product_id, 'ca_designer_image_id', true);
    $img_url = get_post_meta($product_id, 'ca_designer_image_url', true);

    $img_html = '';

    if ($img_id) {
        $img_html = wp_get_attachment_image($img_id, 'medium');
    } elseif (!empty($img_url)) {
        $img_html = '<img src="' . esc_url($img_url) . '" alt="' . esc_attr($name ? $name : 'Designer') . '" />';
    }

    if (!$name && !$bio && !$img_html) {
        return '';
    }

    $html  = '<div class="ca-block ca-designer">';
    $html .= '<h3 class="ca-title">' . esc_html__('Designer', 'woocommerce') . '</h3>';
    $html .= '<div class="ca-designer-wrap">';

    if ($img_html) {
        $html .= '<div class="ca-designer-img">' . $img_html . '</div>';
    }

    $html .= '<div class="ca-designer-text">';

    if ($name) {
        $html .= '<div class="ca-designer-name">' . esc_html($name) . '</div>';
    }

    if ($bio) {
        $html .= '<div class="ca-designer-bio">' . wp_kses_post(wpautop($bio)) . '</div>';
    }

    $html .= '</div></div></div>';

    return $html;
});

// ---------- Downloads ----------
add_shortcode('ca_downloads', function ($atts) {

    if (!function_exists('is_product') || !is_product()) {
        return '';
    }

    $product_id = (int) get_the_ID();
    $items = ca_get_product_meta_json($product_id, 'ca_downloads_json');

    if (empty($items)) {
        return '';
    }

    $html  = '<div class="ca-block ca-downloads">';
    $html .= '<h3 class="ca-title">' . esc_html__('Downloads', 'woocommerce') . '</h3>';
    $html .= '<ul class="ca-downloads-list">';

    foreach ($items as $it) {

        if (!is_array($it)) {
            continue;
        }

        $label = isset($it['label']) ? trim((string) $it['label']) : '';
        $url   = '';

        if (!empty($it['media_url'])) {
            $url = $it['media_url'];
        } elseif (!empty($it['url'])) {
            $url = $it['url'];
        }

        if (!$url) {
            continue;
        }

        if (!$label) {
            $path = parse_url($url, PHP_URL_PATH);
            $label = $path ? basename($path) : 'Download';
        }

        $html .= '<li class="ca-download-item">';
        $html .= '<a href="' . esc_url($url) . '" target="_blank" rel="noopener noreferrer">';
        $html .= esc_html($label);
        $html .= '</a></li>';
    }

    $html .= '</ul></div>';

    return $html;
});

// ---------- Dimensions (images or text fallback) ----------
add_shortcode('ca_dimensions', function ($atts) {

    if (!function_exists('is_product') || !is_product()) {
        return '';
    }

    $product_id = (int) get_the_ID();
    $ids = ca_get_product_meta_json($product_id, 'ca_dimensions_image_ids');
    $ids = array_values(array_filter(array_map('intval', $ids)));

    $html  = '<div class="ca-block ca-dimensions">';
    $html .= '<h3 class="ca-title">' . esc_html__('Dimensions', 'woocommerce') . '</h3>';

    if (!empty($ids)) {
        $html .= '<div class="ca-dimensions-grid">';
        foreach ($ids as $id) {
            if ($id <= 0) {
                continue;
            }
            $html .= '<div class="ca-dimension-img">';
            $html .= wp_get_attachment_image($id, 'large');
            $html .= '</div>';
        }
        $html .= '</div>';
    } else {
        $text = get_post_meta($product_id, 'ca_dimensions_text', true);
        $text = is_string($text) ? trim($text) : '';
        if ($text === '') {
            $html .= '</div>';
            return '';
        }
        $html .= '<div class="ca-dimensions-text">' . ca_format_dimensions_text_html($text) . '</div>';
    }

    $html .= '</div>';

    return $html;
});

// ---------- Related sections (IDs from uploader pass 2, or SKUs from pass 1) ----------
add_shortcode('ca_versions', function () {
    if (!function_exists('is_product') || !is_product()) {
        return '';
    }
    $ids = ca_get_related_product_ids_from_meta((int) get_the_ID(), 'ca_versions_product_ids', 'ca_versions_skus');
    return ca_render_product_cards(__('Versions', 'woocommerce'), $ids);
});

add_shortcode('ca_modules', function () {
    if (!function_exists('is_product') || !is_product()) {
        return '';
    }
    $ids = ca_get_related_product_ids_from_meta((int) get_the_ID(), 'ca_modules_product_ids', 'ca_modules_skus');
    return ca_render_product_cards(__('Modules', 'woocommerce'), $ids);
});

add_shortcode('ca_collection', function () {
    if (!function_exists('is_product') || !is_product()) {
        return '';
    }
    $ids = ca_get_related_product_ids_from_meta((int) get_the_ID(), 'ca_collection_product_ids', 'ca_collection_skus');
    return ca_render_product_cards(__('Discover collection', 'woocommerce'), $ids);
});

// ---------- Allow DWG + ZIP uploads ----------
add_filter('upload_mimes', function ($mimes) {
    $mimes['dwg'] = 'application/acad';
    $mimes['zip'] = 'application/zip';
    return $mimes;
});

add_filter('wp_check_filetype_and_ext', function ($data, $file, $filename, $mimes) {

    $ext = strtolower(pathinfo($filename, PATHINFO_EXTENSION));

    if ($ext === 'dwg') {
        return [
            'ext'             => 'dwg',
            'type'            => 'application/acad',
            'proper_filename' => $filename,
        ];
    }

    if ($ext === 'zip') {
        return [
            'ext'             => 'zip',
            'type'            => 'application/zip',
            'proper_filename' => $filename,
        ];
    }

    return $data;
}, 10, 4);

// ---------- Replace add to cart button (loops) ----------
add_filter('woocommerce_loop_add_to_cart_link', function ($link, $product, $args) {

    $url = get_permalink($product->get_id());
    $label = __('View product', 'woocommerce');

    return sprintf(
        '<a href="%s" class="button">%s</a>',
        esc_url($url),
        esc_html($label)
    );
}, 10, 3);
