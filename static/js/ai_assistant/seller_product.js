(() => {
  'use strict';
  const root = document.getElementById('sellerAssistant');
  if (!root) return;
  const el = id => document.getElementById(id);
  const csrf = root.querySelector('[name=csrfmiddlewaretoken]').value;
  let draft = null, selected = null, previewUrl = null, busy = false;
  const labels = {name: 'Name', category: 'Category', price: 'Selling price', stock_quantity: 'Stock',
    brand: 'Brand', model: 'Model', color: 'Color', material: 'Material', product_type: 'Product type',
    description: 'Description', short_description: 'Short description', seo_title: 'SEO title', seo_description: 'SEO description', compare_price: 'Compare price',
    cost_per_item: 'Cost per item', low_stock_threshold: 'Low stock threshold', sku: 'SKU', barcode: 'Barcode',
    weight: 'Weight (kg)', dimensions: 'Dimensions', is_active: 'Active', is_featured: 'Featured', is_digital: 'Digital'};
  const reviewFields = ['name', 'brand', 'model', 'product_type', 'color', 'material', 'price', 'stock_quantity',
    'description', 'short_description', 'seo_title', 'seo_description'];
  let copyRevision = null;
  const reviewEdits = new Map();

  function invalidateCopy() {
    if (copyRevision !== null) el('sellerCopyStatus').textContent = 'Details changed. Generate a fresh preview.';
    copyRevision = null;
    el('adoptSellerCopy').disabled = true;
  }

  function setBusy(value, status = '') {
    value = value || !!draft?.busy;
    busy = value;
    root.querySelectorAll('button, input, select').forEach(node => { node.disabled = value; });
    const closed = ['created', 'saved_as_product_draft', 'cancelled'].includes(draft?.status);
    el('confirmDraft').disabled = value || !!selected || !!reviewEdits.size || !(draft?.ready_for_confirmation || draft?.can_publish_saved);
    el('saveDraft').disabled = value || !!selected || !!reviewEdits.size || !draft?.ready_for_confirmation;
    for (const id of ['sendMessage', 'sellerMessage', 'chooseImage', 'imageFile', 'draftCategory', 'editDraft', 'cancelDraft']) {
      el(id).disabled = value || closed;
    }
    if (el('sellerReview')?.tagName === 'DETAILS') {
      el('sellerReview').querySelectorAll('input, textarea, button').forEach(node => {
        node.disabled = value || closed || node.id === 'adoptSellerCopy' && copyRevision === null;
      });
    }
    const savedStatus = draft?.status === 'created' ? 'Product published.' : draft?.status === 'saved_as_product_draft'
      ? 'Product saved as a draft.' : draft?.status === 'cancelled' ? 'Draft cancelled.' : 'Your AI draft is saved.';
    el('assistantStatus').textContent = status || (value ? 'Working on your draft…' : savedStatus);
  }
  function showError(message) { el('assistantError').textContent = message; el('assistantError').hidden = !message; }
  function bubble(role, text, image) {
    const row = document.createElement('div'); row.className = `ai-product-bubble ${role}`;
    row.textContent = text;
    if (image) { const img = document.createElement('img'); img.src = image; img.alt = 'Uploaded product image'; row.appendChild(img); }
    el('sellerMessages').appendChild(row); el('sellerMessages').scrollTop = el('sellerMessages').scrollHeight;
  }
  function render(value) {
    if (el('sellerReview')?.tagName === 'DETAILS' && draft?.revision !== value.revision) invalidateCopy();
    if (draft?.id !== value.id) reviewEdits.clear();
    draft = value;
    el('sellerMessages').replaceChildren();
    (draft.messages || []).forEach(message => bubble(message.role, message.text,
      message.text === 'Uploaded a product image.' ? draft.image_url : null));
    if (!draft.messages?.length) bubble('assistant', draft.response);
    el('draftFields').replaceChildren();
    for (const [field, label] of Object.entries(labels)) {
      const dt = document.createElement('dt'); dt.textContent = label;
      const dd = document.createElement('dd'); let text = draft.data[field];
      if (field === 'category') text = draft.categories.find(c => c.id === text)?.name;
      if (typeof text === 'boolean') text = text ? 'Yes' : 'No';
      if (text === null || text === undefined || text === '') text = field === 'sku' ? 'Auto-generated' :
        field === 'is_active' ? (draft.status === 'created' ? 'Yes' : 'No (not published)') : ['is_featured', 'is_digital'].includes(field) ? 'No' : 'Not provided';
      dd.textContent = String(text);
      if (field === 'description') dd.className = 'ai-long-description';
      el('draftFields').append(dt, dd);
    }
    el('draftCurrency').textContent = `Prices are entered in ${draft.currency}, your company's currency for this draft.`;
    el('draftStatus').textContent = draft.status === 'created' ? 'Published' : draft.status === 'saved_as_product_draft'
      ? 'Saved as draft' : draft.status.replaceAll('_', ' ');
    el('draftImage').hidden = !draft.image_url;
    if (draft.image_url) el('draftImage').src = `${draft.image_url}?revision=${draft.revision}`;
    const select = el('draftCategory'); select.replaceChildren(new Option('Select category', ''));
    draft.categories.forEach(category => select.add(new Option(category.name, category.id)));
    select.value = reviewEdits.get('category') ?? (draft.data.category || draft.proposals?.category || '');
    if (el('sellerReview')?.tagName === 'DETAILS') {
      const fields = el('sellerReviewFields');
      fields.replaceChildren();
      for (const field of reviewFields) {
        const label = document.createElement('label');
        label.className = 'form-label w-100';
        const input = document.createElement(field.includes('description') ? 'textarea' : 'input');
        input.id = `review_${field}`;
        input.className = 'form-control';
        input.maxLength = {description: 10000, short_description: 500, seo_title: 70, seo_description: 160}[field] || 200;
        const proposal = draft.data[field] == null ? draft.proposals?.[field] : undefined;
        label.textContent = labels[field] + (proposal ? ' (image proposal)' : '');
        input.value = reviewEdits.get(field) ?? draft.data[field] ?? proposal ?? '';
        input.addEventListener('input', () => {
          reviewEdits.set(field, input.value);
          setBusy(busy);
        });
        if (input.tagName === 'TEXTAREA') input.rows = field === 'description' ? 4 : 2;
        label.appendChild(input);
        fields.appendChild(label);
      }
    }
    const evidence = el('visualEvidence'); evidence.replaceChildren();
    for (const [label, values] of [['Visible features', draft.extracted_data.visible_features],
      ['Visible text', draft.extracted_data.visible_text], ['Uncertain fields', draft.extracted_data.uncertain_fields]]) {
      if (values?.length) { const p = document.createElement('p'); p.textContent = `${label}: ${values.join(', ')}`; evidence.appendChild(p); }
    }
    for (const field of ['brand', 'model', 'color', 'material', 'product_type', 'product_name']) {
      const item = draft.extracted_data[field];
      if (item?.value) {
        const p = document.createElement('p');
        const source = {ocr: 'local OCR', vlm_label: 'visible label', fusion: 'matching label readings', vlm: 'local vision'};
        p.textContent = `${field.replaceAll('_', ' ')}: ${item.value} (${source[item.source] || 'image evidence'})`;
        evidence.appendChild(p);
      }
    }
    for (const warning of draft.extracted_data.analysis_warnings || []) {
      const p = document.createElement('p'); p.textContent = warning; evidence.appendChild(p);
    }
    el('manageProduct').hidden = !draft.manage_url;
    if (draft.manage_url) el('manageProduct').href = draft.manage_url;
    setBusy(false);
    if (draft.busy) {
      setBusy(true, 'A previous request is still processing. Reconnecting…');
      setTimeout(loadDraft, 2500);
    }
  }
  async function request(url, body) {
    const signal = body instanceof FormData && root.dataset.imageTimeout
      ? AbortSignal.timeout(Number(root.dataset.imageTimeout) * 1000) : undefined;
    const response = await fetch(url, {method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin',
      headers: body instanceof FormData ? {'X-CSRFToken': csrf} : {'X-CSRFToken': csrf, 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body), signal});
    const type = response.headers.get('content-type') || '';
    if (!type.includes('application/json')) throw new Error('Your session may have expired. Sign in again and reload.');
    const data = await response.json();
    if (!response.ok) {
      if (response.status === 409) await loadDraft();
      throw new Error(data.error || 'The request could not be completed.');
    }
    return data;
  }
  async function loadDraft() {
    try {
      const suffix = draft ? `?draft_id=${draft.id}` : '';
      const data = await request(root.dataset.draft + suffix);
      if (data.draft) render(data.draft);
      else render((await request(root.dataset.start, {})).draft);
    } catch (error) { showError(error.message); setBusy(false); }
  }
  function removeSelected() {
    selected = null; el('imageFile').value = ''; el('selectedImage').hidden = true;
    if (previewUrl) URL.revokeObjectURL(previewUrl); previewUrl = null;
    setBusy(busy);
  }
  function selectFile(file) {
    if (busy || !file || ['created', 'saved_as_product_draft', 'cancelled'].includes(draft?.status)) return;
    const knownExtension = /\.(jpe?g|jfif|jpe|png|webp)$/i.test(file.name);
    const supportedType = ['image/jpeg', 'image/jpg', 'image/pjpeg', 'image/png', 'image/webp'].includes(file.type);
    if ((!supportedType && !(knownExtension && (!file.type || file.type === 'application/octet-stream'))) || file.size > Number(root.dataset.maxMb) * 1024 * 1024) {
      showError(`Choose a JPG, PNG or WEBP image up to ${root.dataset.maxMb} MB.`); return;
    }
    removeSelected(); selected = file; previewUrl = URL.createObjectURL(file);
    el('selectedPreview').src = previewUrl; el('selectedName').textContent = file.name; el('selectedImage').hidden = false;
    el('confirmDraft').disabled = true;
    el('saveDraft').disabled = true;
    showError('');
  }
  async function send(text) {
    if (busy || !draft) return;
    const message = text ?? el('sellerMessage').value.trim();
    if (!selected && !message) return;
    showError(''); setBusy(true, selected ? 'Analyzing your product image…' : 'Updating your draft…');
    try {
      if (selected) {
        bubble('user', '', previewUrl); bubble('assistant', 'I’m analyzing this product…');
        const body = new FormData(); body.append('draft_id', draft.id); body.append('revision', draft.revision); body.append('image', selected);
        const data = await request(root.dataset.upload, body); removeSelected(); render(data.draft);
      }
      if (message) {
        setBusy(true); bubble('user', message);
        render((await request(root.dataset.chat, {draft_id: draft.id, revision: draft.revision, message})).draft);
        el('sellerMessage').value = '';
      }
    } catch (error) {
      if (error.name === 'TimeoutError') {
        await loadDraft();
        showError('Image analysis reached its time limit. Retry or enter product details manually.');
      } else showError(error.message);
    }
    finally { setBusy(false); }
  }
  el('sellerComposer').addEventListener('submit', event => { event.preventDefault(); send(); });
  el('chooseImage').addEventListener('click', () => el('imageFile').click());
  el('imageFile').addEventListener('change', event => selectFile(event.target.files[0]));
  el('removeImage').addEventListener('click', removeSelected);
  const zone = el('uploadZone');
  zone.addEventListener('click', () => { if (!busy) el('imageFile').click(); });
  zone.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); zone.click(); } });
  zone.addEventListener('dragover', event => { event.preventDefault(); zone.classList.add('dragging'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragging'));
  zone.addEventListener('drop', event => { event.preventDefault(); zone.classList.remove('dragging'); selectFile(event.dataTransfer.files[0]); });
  if (el('sellerReview')?.tagName === 'DETAILS') {
    const values = () => Object.fromEntries([...reviewFields.map(field => [field, el(`review_${field}`).value.trim() || null]),
      ['category', el('draftCategory').value || null]]);
    async function reviewRequest(operation, extra) {
      return request(root.dataset.chat, {draft_id: draft.id, revision: draft.revision, operation, ...extra});
    }
    el('sellerReview').addEventListener('input', invalidateCopy);
    el('draftCategory').addEventListener('change', event => {
      reviewEdits.set('category', event.target.value);
      invalidateCopy();
      setBusy(busy);
    });
    el('applySellerReview').addEventListener('click', async () => {
      if (busy || !draft) return;
      const details = values();
      showError(''); setBusy(true);
      try {
        const result = await reviewRequest('review', {values: details});
        if (!result.review_error) reviewEdits.clear();
        render(result.draft);
        if (result.review_error) showError(result.draft.response);
      }
      catch (error) { showError(error.message); }
      finally { setBusy(false); }
    });
    el('verifySellerLabels')?.addEventListener('click', async () => {
      if (busy || !draft) return;
      setBusy(true); showError('');
      try {
        render((await reviewRequest('verify_labels', {})).draft);
      } catch (error) { showError(error.message); }
      finally { setBusy(false); }
    });
    el('generateSellerCopy').addEventListener('click', async () => {
      if (busy || !draft) return;
      if (Object.entries(values()).some(([key, value]) => (value ?? '') !== String(draft.data[key] ?? ''))) {
        showError('Apply the reviewed details before generating a description.');
        return;
      }
      invalidateCopy();
      showError(''); setBusy(true);
      try {
        const result = await reviewRequest('compose', {notes: el('sellerListingNotes').value});
        render(result.draft);
        el('sellerCopyPreview').textContent = result.description || '';
        el('sellerCopyStatus').textContent = result.description ? 'Review the preview before using it.' : result.draft.response;
        if (result.description) copyRevision = draft.revision;
      } catch (error) { showError(error.message); }
      finally { setBusy(false); }
    });
    el('adoptSellerCopy').addEventListener('click', () => {
      if (copyRevision !== draft.revision) return;
      el('review_description').value = el('sellerCopyPreview').textContent;
      reviewEdits.set('description', el('review_description').value);
      invalidateCopy();
      setBusy(false);
      el('sellerCopyStatus').textContent = 'Description copied to the review form. Apply reviewed details to keep it.';
    });
  } else {
    el('draftCategory').addEventListener('change', event => { if (event.target.value) send(`category: ${event.target.value}`); });
  }
  el('editDraft').addEventListener('click', () => {
    if (el('review_name')) {
      el('sellerReview').open = true;
      el('review_name').focus();
    } else {
      el('sellerMessage').focus();
    }
  });
  for (const [button, endpoint] of [['saveDraft', 'save'], ['confirmDraft', 'publish'], ['cancelDraft', 'cancel']]) {
    el(button).addEventListener('click', async () => {
      if (busy || !draft) return;
      setBusy(true); showError('');
      try { render((await request(root.dataset[endpoint], {draft_id: draft.id, revision: draft.revision})).draft); }
      catch (error) { showError(error.message); }
      finally { setBusy(false); }
    });
  }
  el('newDraft').addEventListener('click', async () => {
    if (busy) return;
    setBusy(true); showError('');
    try { removeSelected(); render((await request(root.dataset.start, {})).draft); }
    catch (error) { showError(error.message); }
    finally { setBusy(false); }
  });
  loadDraft();
})();
