from django.shortcuts import render, get_object_or_404, redirect
from django.conf import settings
from django.utils.text import slugify
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q, Avg, F
from django.http import JsonResponse
from django.utils import timezone
from django.core.exceptions import ObjectDoesNotExist
from .models import Product, Category, ProductReview, ProductImage, Wishlist
from .forms import ProductForm, ProductReviewForm, ProductImageForm, ProductAttributesForm
from .services.product_service import storefront_products
from apps.ai_assistant.models import UserProductInterest

def product_list(request, category_slug=None):
    """Display list of products with filtering and search"""
    products = storefront_products().select_related('company').prefetch_related('images')
    
    # Product type filter
    product_type = request.GET.get('type')
    if product_type == 'featured':
        products = products.filter(is_featured=True)
    elif product_type == 'new':
        # Products from last 30 days
        from django.utils import timezone
        thirty_days_ago = timezone.now() - timezone.timedelta(days=30)
        products = products.filter(created_at__gte=thirty_days_ago)
    elif product_type == 'discount':
        products = products.filter(compare_price__gt=F('price'))
    elif product_type == 'most_reviewed':
        products = products.filter(total_reviews__gt=0)
    elif product_type == 'most_bought':
        products = products.filter(total_sold__gt=0)
    
    # Category filter
    if category_slug:
        category = get_object_or_404(Category, slug=category_slug)
        products = products.filter(category=category)
    elif request.GET.get('category'):
        category = get_object_or_404(Category, slug=request.GET.get('category'))
        products = products.filter(category=category)
    else:
        category = None
    
    # Search filter
    search_query = request.GET.get('q')
    if search_query:
        products = products.filter(
            Q(name__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(short_description__icontains=search_query)
        )
    
    # Price filter
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')
    if min_price:
        products = products.filter(price__gte=min_price)
    if max_price:
        products = products.filter(price__lte=max_price)
    
    # Sorting - adjust default based on type
    default_sort = '-created_at'
    if product_type == 'most_reviewed':
        default_sort = '-total_reviews'
    elif product_type == 'most_bought':
        default_sort = '-total_sold'
    
    sort_by = request.GET.get('sort', default_sort)
    sort_options = {
        '-created_at': 'Latest',
        'price': 'Price: Low to High',
        '-price': 'Price: High to Low',
        'name': 'Name: A to Z',
        '-name': 'Name: Z to A',
        '-total_sold': 'Best Selling',
    }
    
    products = products.order_by(sort_by)
    
    # Pagination
    paginator = Paginator(products, 12)
    page = request.GET.get('page')
    products = paginator.get_page(page)
    
    # Get all categories for sidebar
    categories = Category.objects.filter(is_active=True)
    
    # Wishlist IDs for the current user
    wishlist_product_ids = set()
    if request.user.is_authenticated:
        wishlist_product_ids = set(
            Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True)
        )

    context = {
        'products': products,
        'categories': categories,
        'current_category': category,
        'search_query': search_query,
        'sort_by': sort_by,
        'sort_options': sort_options,
        'wishlist_product_ids': wishlist_product_ids,
    }
    
    return render(request, 'products/list.html', context)

def product_detail(request, slug):
    """Display product details"""
    product = get_object_or_404(storefront_products(), slug=slug)
    if request.user.is_authenticated and request.user.role in {"customer", "retailer"}:
        UserProductInterest.objects.create(
            user=request.user,
            product=product,
            interest_type="view",
            weight=1.0,
            metadata={"source": "product_detail"},
        )
    reviews = product.reviews.filter(is_approved=True)[:10]
    
    # Get average rating
    avg_rating = product.reviews.filter(is_approved=True).aggregate(Avg('rating'))['rating__avg'] or 0
    
    # Related products from same category
    related_products = Product.objects.filter(
        category=product.category,
        is_active=True
    ).exclude(id=product.id)[:4]
    
    # Review form
    review_form = ProductReviewForm()

    # Check if user has wishlisted this product
    is_wishlisted = False
    if request.user.is_authenticated:
        is_wishlisted = Wishlist.objects.filter(user=request.user, product=product).exists()
    
    context = {
        'product': product,
        'reviews': reviews,
        'avg_rating': avg_rating,
        'related_products': related_products,
        'review_form': review_form,
        'is_wishlisted': is_wishlisted,
    }
    
    main_image = product.images.filter(is_main=True).first() or product.images.first()
    context['seo_image_url'] = request.build_absolute_uri(main_image.image.url) if main_image else ''
    return render(request, 'products/detail.html', context)

@login_required
def add_review(request, slug):
    """Add a review for a product"""
    product = get_object_or_404(Product, slug=slug)
    
    if request.method == 'POST':
        form = ProductReviewForm(request.POST)
        if form.is_valid():
            review = form.save(commit=False)
            review.product = product
            review.user = request.user
            review.save()
            
            # Update product average rating
            avg_rating = product.reviews.filter(is_approved=True).aggregate(Avg('rating'))['rating__avg'] or 0
            product.average_rating = avg_rating
            product.total_reviews = product.reviews.filter(is_approved=True).count()
            product.save()
            
            messages.success(request, 'Review added successfully!')
            return redirect('products:detail', slug=product.slug)
    
    return redirect('products:detail', slug=product.slug)

# Product CRUD Views for Company
def _can_manage_product(user, product):
    try:
        if user.role == 'company':
            company = user.company_profile
            return company.is_active and product.company_id == company.pk
        if user.role == 'seller':
            seller = user.seller_profile
            return (seller.is_active and seller.company.is_active and product.seller_id == seller.pk
                    and product.company_id == seller.company_id)
    except ObjectDoesNotExist:
        pass
    return False


@login_required
def product_manage(request):
    """Manage products - for company and seller"""
    if request.user.role == 'company':
        products = Product.objects.filter(company=request.user.company_profile).select_related('category').prefetch_related('images')
    elif request.user.role == 'seller':
        products = Product.objects.filter(seller=request.user.seller_profile).select_related('category').prefetch_related('images')
    else:
        messages.error(request, 'You do not have permission to manage products')
        return redirect('dashboard:index')
    
    categories = Category.objects.filter(is_active=True)
    
    context = {
        'products': products.order_by('-created_at'),
        'total_products': products.count(),
        'active_products': products.filter(is_active=True).count(),
        'low_stock_count': products.filter(stock_quantity__lte=F('low_stock_threshold')).count(),
        'featured_count': products.filter(is_featured=True).count(),
        'categories': categories,
        'seller': getattr(request.user, 'seller_profile', None),
        'company': getattr(request.user, 'company_profile', None),
    }
    return render(request, 'products/manage.html', context)

@login_required
def product_create(request):
    """Create new product"""
    
    if request.user.role == 'company':
        try:
            company = request.user.company_profile
            seller = None
        except:
            messages.error(request, 'Company profile not found. Please contact support.')
            return redirect('dashboard:index')
    elif request.user.role == 'seller':
        try:
            seller = request.user.seller_profile
            company = seller.company
        except:
            messages.error(request, 'Seller profile not found. Please contact support.')
            return redirect('dashboard:index')
    else:
        messages.error(request, 'You do not have permission to add products')
        return redirect('dashboard:index')
    
    company_currency = company.currency if company else 'USD'
    from apps.core.currency import CURRENCY_SYMBOLS
    company_currency_symbol = CURRENCY_SYMBOLS.get(company_currency, '$')
    attributes_form = ProductAttributesForm(request.POST if request.method == 'POST' else None)
    
    if request.method == 'POST':
        form = ProductForm(request.POST)
        if form.is_valid() and attributes_form.is_valid():
            try:
                from apps.products.services.product_service import create_product
                from apps.ai_assistant.services.draft_images import validate_product_image
                images = [validate_product_image(image) for image in request.FILES.getlist('images')]
                product = create_product(company=company, seller=seller,
                                         product_data=form.cleaned_data, images=images,
                                         currency=company_currency, attributes=attributes_form.cleaned_data)

                messages.success(request, f'Product "{product.name}" created successfully!')
                if request.POST.get('action') == 'save_and_add':
                    return redirect('products:create')
                return redirect('products:manage')
            except Exception as e:
                messages.error(request, f'Error creating product: {str(e)}')
        else:
            messages.error(request, 'Please correct the errors below.')
    else:
        form = ProductForm()
    
    # Get categories for form
    categories = Category.objects.filter(is_active=True)
    
    context = {
        'form': form,
        'attributes_form': attributes_form,
        'categories': categories,
        'is_edit': False,
        'company_currency': company_currency,
        'company_currency_symbol': company_currency_symbol,
        'ai_analysis_timeout': settings.AI_IMAGE_BUDGET + settings.SELLER_DESCRIPTION_TIMEOUT + 10,
        'ai_description_timeout': settings.SELLER_DESCRIPTION_TIMEOUT + 10,
        'ocr_enabled': settings.OCR_ENABLED,
        'ai_image_max_mb': settings.AI_PRODUCT_MAX_IMAGE_MB,
        'ai_seo_timeout': settings.OLLAMA_TIMEOUT * 2 + 15,
        'seller': seller,
        'company': company,
    }
    return render(request, 'products/form.html', context)

@login_required
def product_edit(request, product_id):
    """Edit existing product"""
    product = get_object_or_404(Product, id=product_id)
    if not _can_manage_product(request.user, product):
        messages.error(request, 'You do not have permission to edit products')
        return redirect('dashboard:index')
        
    company = product.company
    company_currency = company.currency if company else 'USD'
    from apps.core.currency import CURRENCY_SYMBOLS, convert_currency
    company_currency_symbol = CURRENCY_SYMBOLS.get(company_currency, '$')
    attributes_form = ProductAttributesForm(request.POST if request.method == 'POST' else None,
                                            initial=product.attributes)
    
    if request.method == 'POST':
        form = ProductForm(request.POST, instance=product)
        if form.is_valid() and attributes_form.is_valid():
            product = form.save(commit=False)
            product.attributes = attributes_form.cleaned_data
            
            # Convert price fields from Company currency to USD!
            if company_currency != 'USD':
                if product.price:
                    product.price = convert_currency(product.price, 'USD', company_currency)
                if product.compare_price:
                    product.compare_price = convert_currency(product.compare_price, 'USD', company_currency)
                if product.cost_per_item:
                    product.cost_per_item = convert_currency(product.cost_per_item, 'USD', company_currency)
            
            product.save()
            messages.success(request, f'Product "{product.name}" updated successfully!')
            return redirect('products:manage')
    else:
        # Pre-convert prices from USD to company currency for editing form
        if company_currency != 'USD':
            if product.price:
                product.price = convert_currency(product.price, company_currency, 'USD')
            if product.compare_price:
                product.compare_price = convert_currency(product.compare_price, company_currency, 'USD')
            if product.cost_per_item:
                product.cost_per_item = convert_currency(product.cost_per_item, company_currency, 'USD')
        form = ProductForm(instance=product)
    

    context = {
        'form': form,
        'product': product,
        'categories': form.fields['category'].queryset,
        'existing_images': product.images.all(),
        'is_edit': True,
        'company_currency': company_currency,
        'company_currency_symbol': company_currency_symbol,
    }
    context['seller'] = getattr(request.user, 'seller_profile', None)
    context['attributes_form'] = attributes_form
    context['company'] = company
    return render(request, 'products/form.html', context)
@login_required

@login_required
def product_delete(request, product_id):
    """Delete product using AJAX or normal form submission."""
    product = get_object_or_404(Product, id=product_id)

    # Check permissions
    if not _can_manage_product(request.user, product):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse(
                {'success': False, 'message': 'Permission denied.'},
                status=403
            )

        messages.error(
            request,
            'You do not have permission to delete this product'
        )
        return redirect('dashboard:index')

    if request.method == 'POST':
        product_name = product.name
        product.delete()

        # AJAX response
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': f'"{product_name}" deleted successfully!',
                'product_id': product_id
            })

        messages.success(
            request,
            f'Product "{product_name}" deleted successfully!'
        )
        return redirect('products:manage')

    return render(request, 'products/delete.html', {
        'product': product,
        'seller': getattr(request.user, 'seller_profile', None),
        'company': product.company
    })

@login_required
def product_images(request, product_id):
    """Manage product images"""
    product = get_object_or_404(Product, id=product_id)
    
    if not _can_manage_product(request.user, product):
        messages.error(request, 'You do not have permission to manage images for this product')
        return redirect('dashboard:index')
    
    if request.method == 'POST':
        form = ProductImageForm(request.POST, request.FILES)
        if form.is_valid():
            image = form.save(commit=False)
            image.product = product
            image.save()
            messages.success(request, 'Image added successfully!')
            return redirect('products:images', product_id=product.id)
    
    images = product.images.all()
    context = {
        'product': product,
        'images': images,
        'form': ProductImageForm(),
        'seller': getattr(request.user, 'seller_profile', None), 'company': product.company,
    }
    return render(request, 'products/images.html', context)

@login_required
def product_image_delete(request, image_id):
    """Delete product image"""
    image = get_object_or_404(ProductImage, id=image_id)
    if not _can_manage_product(request.user, image.product):
        messages.error(request, 'You do not have permission to manage images for this product')
        return redirect('dashboard:index')
    product_id = image.product.id
    
    if request.method == 'POST':
        image.delete()
        messages.success(request, 'Image deleted successfully!')
    
    return redirect('products:images', product_id=product_id)







import json
from django.http import JsonResponse
from django.contrib.auth.decorators import user_passes_test
from .models import Product, Category, ProductReview, ProductImage
from .forms import ProductForm, ProductReviewForm, ProductImageForm, CategoryForm

def is_admin(user):
    return user.is_superuser or getattr(user, 'role', '') == 'admin'

# Category Management Views
@login_required
@user_passes_test(is_admin)
def category_list(request):
    """List all categories for admin"""
    categories = Category.objects.all()
    print("VIEW HIT")
    return render(request, 'products/categories/category_list.html', {'categories': categories})

@login_required
@user_passes_test(is_admin)
def category_create(request):
    """Create new category"""
    if request.method == 'POST':
        form = CategoryForm(request.POST, request.FILES)
        if form.is_valid():
            category = form.save()
            messages.success(request, f'Category "{category.name}" created successfully!')
            return redirect('products:category_list')
    else:
        form = CategoryForm()
    
    return render(request, 'products/categories/form.html', {'form': form, 'is_edit': False})

@login_required
@user_passes_test(is_admin)
def category_edit(request, category_id):
    """Edit category"""
    category = get_object_or_404(Category, id=category_id)
    
    if request.method == 'POST':
        form = CategoryForm(request.POST, request.FILES, instance=category)
        if form.is_valid():
            category = form.save()
            messages.success(request, f'Category "{category.name}" updated successfully!')
            return redirect('products:category_list')
    else:
        form = CategoryForm(instance=category)
    
    return render(request, 'products/categories/form.html', {'form': form, 'category': category, 'is_edit': True})

@login_required
@user_passes_test(is_admin)
def category_delete(request, category_id):
    """Delete category"""
    category = get_object_or_404(Category, id=category_id)
    
    if request.method == 'POST':
        category_name = category.name
        category.delete()
        messages.success(request, f'Category "{category_name}" deleted successfully!')
        return redirect('products:category_list')
    
    return render(request, 'products/categories/delete.html', {'category': category})



def api_products(request):
    """API endpoint for products with filtering"""
    products = storefront_products().prefetch_related('images')
    
    # Product type filter
    product_type = request.GET.get('type')
    if product_type == 'featured':
        products = products.filter(is_featured=True)
    elif product_type == 'new':
        # Products from last 30 days
        from django.utils import timezone
        thirty_days_ago = timezone.now() - timezone.timedelta(days=30)
        products = products.filter(created_at__gte=thirty_days_ago)
    elif product_type == 'discount':
        products = products.filter(compare_price__gt=models.F('price'))
    elif product_type == 'most_reviewed':
        products = products.filter(total_reviews__gt=0).order_by('-total_reviews')
    elif product_type == 'most_bought':
        products = products.filter(total_sold__gt=0).order_by('-total_sold')
    
    # Category filter
    category_slug = request.GET.get('category')
    if category_slug:
        products = products.filter(category__slug=category_slug)
    
    # Search filter
    search_query = request.GET.get('search')
    if search_query:
        products = products.filter(
            Q(name__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(short_description__icontains=search_query)
        )
    
    # Default ordering based on type
    if product_type == 'most_reviewed':
        products = products.order_by('-total_reviews')[:12]
    elif product_type == 'most_bought':
        products = products.order_by('-total_sold')[:12]
    else:
        products = products.order_by('-created_at')[:12]
    
    # Prepare data
    products_data = []
    for product in products:
        images = list(product.images.all())
        image_url = images[0].image.url if images else None
        
        products_data.append({
            'id': product.id,
            'name': product.name,
            'slug': product.slug,
            'price': float(product.price),
            'compare_price': float(product.compare_price) if product.compare_price else None,
            'discount_percentage': product.discount_percentage,
            'average_rating': float(product.average_rating) if product.average_rating else 0,
            'total_reviews': product.total_reviews,
            'image': image_url,
        })
    
    return JsonResponse({
        'products': products_data,
        'total': len(products_data)
    })


@login_required
def wishlist_toggle(request, product_id):
    """Toggle product in/out of user wishlist via AJAX POST"""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    product = get_object_or_404(Product, id=product_id, is_active=True)
    wishlist_item, created = Wishlist.objects.get_or_create(
        user=request.user, product=product
    )
    if not created:
        wishlist_item.delete()
        return JsonResponse({'status': 'removed', 'message': 'Removed from wishlist'})
    return JsonResponse({'status': 'added', 'message': 'Added to wishlist'})


@login_required
def wishlist_view(request):
    """View wishlist page"""
    wishlist_items = Wishlist.objects.filter(
        user=request.user
    ).select_related('product', 'product__category', 'product__company').prefetch_related('product__images')

    context = {
        'wishlist_items': wishlist_items,
        'wishlist_count': wishlist_items.count(),
    }
    return render(request, 'products/wishlist.html', context)
