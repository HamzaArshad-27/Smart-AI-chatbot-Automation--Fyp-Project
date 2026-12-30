(() => {
  'use strict';
  const panel = document.getElementById('productAutofill');
  const input = document.getElementById('imageInput');
  const form = document.getElementById('productForm');
  if (!panel || !input || !form) return;
  const status = document.getElementById('autofillStatus');
  const retry = document.getElementById('retryAutofill');
  const dirty = new Set();
  const edits = new Map();
  const fieldIds = {name: 'id_name', category: 'id_category', description: 'id_description',
    brand: 'optionalBrand', model: 'optionalModel', product_type: 'optionalType', color: 'optionalColor', material: 'optionalMaterial',
    short_description: 'id_short_description', seo_title: 'seoTitle', seo_description: 'seoDescription'};
  let sequence = 0, controller = null, lastFile = null;
  form.querySelectorAll('input, textarea, select').forEach(field => {
    const mark = () => {
      if (!field.id) return;
      dirty.add(field.id);
      edits.set(field.id, (edits.get(field.id) || 0) + 1);
    };
    field.addEventListener('input', mark);
    field.addEventListener('change', mark);
  });

  function fill(id, value, initial, explicitBlank = false) {
    const field = document.getElementById(id);
    if (!field || value === null || value === undefined || value === '' || dirty.has(id) && !explicitBlank) return false;
    // Never replace existing/manual information, including edits during inference.
    if (field.value !== initial[id] || (field.value.trim() && !field.classList.contains('ai-filled'))) return false;
    field.value = String(value);
    field.classList.add('ai-filled');
    field.title = 'Suggested from the uploaded image. Review before publishing.';
    // Update existing live-preview listeners without marking generated data manual.
    field.dispatchEvent(new Event('input', {bubbles: true}));
    dirty.delete(id);
    return true;
  }

  async function analyze(force = false, labelsOnly = false) {
    const file = input.files[0];
    if (!file) {
      sequence++; controller?.abort(); lastFile = null;
      status.textContent = 'Upload a product photo to automatically fill its visible information.';
      retry.hidden = true;
      return;
    }
    const key = `${file.name}:${file.size}:${file.lastModified}`;
    if (!force && lastFile === key) return;
    if (lastFile && lastFile !== key) {
      // Proposals from the prior photo are stale. Keep any field the owner edited.
      for (const id of Object.values(fieldIds)) {
        const field = document.getElementById(id);
        if (!dirty.has(id) && field?.classList.contains('ai-filled')) {
          field.value = '';
          field.title = '';
          field.classList.remove('ai-filled');
          field.dispatchEvent(new Event('input', {bubbles: true}));
          dirty.delete(id);
        }
      }
    }
    lastFile = key;
    const turn = ++sequence;
    controller?.abort(); controller = new AbortController();
    const currentController = controller;
    const initial = {};
    form.querySelectorAll('[id]').forEach(field => { if ('value' in field) initial[field.id] = field.value; });
    const body = new FormData();
    const fallbackName = {'image/jpeg': 'product.jpg', 'image/jpg': 'product.jpg',
      'image/png': 'product.png', 'image/webp': 'product.webp'}[file.type] || 'product';
    body.append('image', file, file.name || fallbackName);
    if (labelsOnly) body.append('labels_only', '1');
    const started = Date.now();
    status.textContent = labelsOnly ? 'Reading printed labels locally…' : 'Analyzing with local vision. You can enter details while it runs.';
    retry.hidden = true;
    const progress = setInterval(() => {
      if (turn === sequence) status.textContent = `${labelsOnly ? 'Reading printed labels' : 'Analyzing the photo and drafting the description'} (${Math.round((Date.now() - started) / 1000)}s). You can enter other details while it runs.`;
    }, 5000);
    const timer = setTimeout(() => currentController.abort(), Number(panel.dataset.timeout) * 1000);
    try {
      const response = await fetch(panel.dataset.url, {method: 'POST', body,
        headers: {'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
        credentials: 'same-origin', signal: currentController.signal});
      if (turn !== sequence) return;
      if (response.redirected || !(response.headers.get('content-type') || '').includes('application/json')) {
        throw new Error('Your session expired or the request was rejected. Refresh and try again.');
      }
      const data = await response.json();
      if (turn !== sequence) return;
      if (!response.ok) throw new Error(data.error || 'The image could not be analyzed.');
      const warnings = (data.analysis_warnings || []).filter(value => typeof value === 'string').join(' ');
      if (data.identification !== 'single_product') {
        // OCR can still identify explicit printed labels when vision is unavailable.
        for (const field of ['brand', 'model']) fill(fieldIds[field], data.fields?.[field], initial);
        status.textContent = labelsOnly ? 'Check the printed label proposals. Enter any missing labels manually.' : data.identification === 'multiple_products'
          ? 'Several products are visible. Upload a photo of just the product you want to list, or enter its details.'
          : warnings ? `Vision could not identify the product. ${warnings} Any reliable printed brand/model labels were filled.`
          : (data.identification_reason || 'The model could not recognize the general product type. A brand or exact model is not required. Try a clear photo of one main product.');
        retry.hidden = false; return;
      }
      const filled = [];
      for (const [field, value] of Object.entries(data.fields || {})) {
        if (fieldIds[field] && fill(fieldIds[field], value, initial)) {
          filled.push(field.replaceAll('_', ' '));
          if (data.sources?.[field]) {
            const source = {ocr: 'local OCR', vlm_label: 'visible label', fusion: 'matching label readings', vlm: 'local vision'};
            document.getElementById(fieldIds[field]).title = `Proposed from ${source[data.sources[field]] || 'image evidence'}. Review before saving.`;
          }
        }
      }
      fill('optionalBrand', data.brand, initial);
      fill('optionalType', data.product_type, initial);
      const seoStatus = document.getElementById('seoStatus');
      if (seoStatus && (data.fields?.seo_title || data.fields?.seo_description)) seoStatus.textContent = 'SEO suggestions are ready. Review or edit them before publishing.';
      status.textContent = (filled.length ? `Automatically filled: ${filled.join(', ')}.` : 'Your existing information was preserved.')
        + ' Review the details and enter the selling price, stock and any missing information.'
        + (!data.fields?.category ? ' Please select an existing category.' : '')
        + (data.review_fields?.length ? ` Please check these tentative suggestions: ${data.review_fields.join(', ')}.` : '')
        + (data.description_guidance ? ` ${data.description_guidance}` : '')
        + (warnings ? ` Analysis warning: ${warnings}` : '');
      retry.hidden = !(warnings || data.description_guidance);
    } catch (error) {
      if (turn !== sequence) return;
      status.textContent = error.name === 'AbortError'
        ? 'Image analysis timed out. Retry or fill the fields manually.' : error.message;
      retry.hidden = false;
    } finally { clearTimeout(timer); clearInterval(progress); }
  }
  input.addEventListener('change', () => analyze());
  input.addEventListener('productimageschanged', () => analyze());
  retry.addEventListener('click', () => analyze(true));
  document.getElementById('verifyProductLabels')?.addEventListener('click', () => analyze(true, true));
  const copyTools = document.getElementById('listingCopyTools');
  if (copyTools) {
    const generate = document.getElementById('generateListingCopy');
    const adopt = document.getElementById('adoptListingCopy');
    const notes = document.getElementById('listingNotes');
    const copyStatus = document.getElementById('listingCopyStatus');
    const preview = document.getElementById('listingCopyPreview');
    const description = document.getElementById(fieldIds.description);
    const facts = () => Object.fromEntries(['name', 'category', 'brand', 'model', 'product_type', 'color', 'material',
      'description', 'short_description']
      .map(field => [field, document.getElementById(fieldIds[field])?.value || '']));
    const snapshot = () => JSON.stringify({facts: facts(), notes: notes.value});
    let source = null;
    function validatePreview() {
      adopt.disabled = !source || source !== snapshot();
      if (source && adopt.disabled) copyStatus.textContent = 'Details changed. Generate a fresh preview.';
    }
    form.addEventListener('input', validatePreview);
    form.addEventListener('change', validatePreview);
    generate.addEventListener('click', async () => {
      const submitted = snapshot();
      generate.disabled = adopt.disabled = true;
      source = null;
      preview.textContent = '';
      copyStatus.textContent = 'Generating a description from the details you reviewed…';
      try {
        const response = await fetch(copyTools.dataset.url, {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
          body: submitted, signal: AbortSignal.timeout(Number(copyTools.dataset.timeout || 100) * 1000)});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Description generation failed.');
        source = submitted;
        preview.textContent = data.description;
        copyStatus.textContent = 'Review the generated description before using it.';
        validatePreview();
      } catch (error) {
        copyStatus.textContent = error.name === 'TimeoutError'
          ? 'Description generation timed out. Retry or enter the description manually.' : error.message;
      }
      finally { generate.disabled = false; }
    });
    adopt.addEventListener('click', () => {
      if (!source || source !== snapshot()) return;
      description.value = preview.textContent;
      source = null;
      description.dispatchEvent(new Event('input', {bubbles: true}));
      copyStatus.textContent = 'Description copied to the form. You can edit it before saving.';
    });
  }
  const seoButton = document.getElementById('generateSeo');
  seoButton?.addEventListener('click', async () => {
    const seoStatus = document.getElementById('seoStatus');
    const snapshot = {};
    const versions = new Map(edits);
    for (const id of ['seoTitle', 'seoDescription']) snapshot[id] = document.getElementById(id).value;
    const timeout = new AbortController();
    const timer = setTimeout(() => timeout.abort(), Number(seoButton.dataset.timeout) * 1000);
    seoButton.disabled = true;
    seoStatus.textContent = 'Generating SEO from the product information…';
    try {
      const response = await fetch(seoButton.dataset.url, {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
        body: JSON.stringify({name: document.getElementById('id_name').value,
          description: document.getElementById('id_description').value,
          short_description: document.getElementById('id_short_description').value}), signal: timeout.signal});
      if (response.redirected || !(response.headers.get('content-type') || '').includes('application/json')) {
        throw new Error('Your session expired or the request was rejected. Refresh and try again.');
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'SEO generation failed.');
      let count = 0;
      for (const field of ['seo_title', 'seo_description']) {
        const id = fieldIds[field];
        if (edits.get(id) === versions.get(id) && fill(id, data.fields?.[field], snapshot, !snapshot[id])) count++;
      }
      seoStatus.textContent = count ? 'SEO fields filled. Review them, then publish to save.' : 'Existing SEO edits were preserved. Clear a field to replace it.';
    } catch (error) {
      seoStatus.textContent = error.name === 'AbortError' ? 'SEO generation timed out. Retry or enter SEO manually.' : error.message;
    } finally { clearTimeout(timer); seoButton.disabled = false; }
  });
})();
