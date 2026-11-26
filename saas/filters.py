# Copyright (c) 2026, DjaoDjin inc.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED
# TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR
# PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
# CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
# EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
# PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS;
# OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY,
# WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR
# OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF
# ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
from __future__ import unicode_literals

import logging, operator
from functools import reduce

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast
from rest_framework.filters import (OrderingFilter as BaseOrderingFilter,
    SearchFilter as BaseSearchFilter, BaseFilterBackend)

from . import settings
from .compat import force_str, six, timezone_or_utc
from .helpers import datetime_or_now
from .utils import is_mail_provider_domain

LOGGER = logging.getLogger(__name__)


def search_terms_as_list(params):
    """
    Search terms are set by a ?q=... query parameter.
    When multiple search terms must be matched, they can be delimited
    by a comma.
    """
    params = params.replace('\x00', '')  # strip null characters
    results = []
    inside = False
    first = 0
    for last, letter in enumerate(params):
        if inside:
            if letter == '"':
                if first < last:
                    results += [params[first:last]]
                first = last + 1
                inside = False
        else:
            if letter in (',',):
                if first < last:
                    results += [params[first:last]]
                first = last + 1
            elif letter == '"':
                inside = True
                first = last + 1
    if first < len(params):
        results += [params[first:len(params)]]
    return results


class ActiveFilter(BaseSearchFilter):
    """
    All items which have `is_active == True` only.
    """
    is_active_param = 'active'

    def filter_queryset(self, request, queryset, view):
        is_active = request.query_params.get(self.is_active_param)
        if is_active is not None:
            queryset = queryset.filter(is_active=bool(is_active))
        return queryset


    def get_schema_operation_parameters(self, view):
        fields = super(ActiveFilter, self).get_schema_operation_parameters(view)
        fields += [{
            'name': self.is_active_param,
            'required': False,
            'in': 'query',
            'description': force_str("True when customers can subscribe"\
                " to the plan"),
            'schema': {
                'type': 'string',
            },
        }]
        return fields


class SearchFilter(BaseSearchFilter):

    search_field_param = settings.SEARCH_FIELDS_PARAM

    def filter_queryset(self, request, queryset, view):
        #pylint:disable=too-many-locals
        search_fields = self.get_valid_fields(request, queryset, view)
        search_terms = self.get_search_terms(request)
        LOGGER.debug("[SearchFilter.filter_queryset] search_terms=%s, "\
            "search_fields=%s", search_terms, search_fields)

        if not search_fields or not search_terms:
            return queryset

        json_field = self.get_json_field(view)
        json_field_as_json = '%s_json' % (json_field if json_field else "")
        model_search_fields = []
        json_search_fields = []
        for field in search_fields:
            field_name = field
            lookup = self.lookup_prefixes.get(field_name[0])
            if lookup:
                field_name = field_name[1:]
            if json_field and field_name.startswith('%s__' % json_field):
                json_field_name = field_name.replace(
                    json_field, json_field_as_json)
                json_search_fields += [
                    (lookup + json_field_name) if lookup else json_field_name]
            else:
                model_search_fields += [field]
        if json_search_fields:
            json_field_valid = "%s_valid" % json_field_as_json
            if settings.IS_JSON_SQL_FEATURE_AVAILABLE:
                queryset = queryset.annotate(
                    **{json_field_valid: RawSQL("%s IS JSON" % json_field, [])})
            else:
                # sqlite3 defines a `JSON_VALID` function.
                # PostgresQL < 16 requires to create a database function.
                queryset = queryset.annotate(**{json_field_valid: models.Func(
                    json_field, function='JSON_VALID',
                    output_field=models.BooleanField())})
            queryset = queryset.annotate(
                    **{json_field_as_json: models.Case(
                    models.When(models.Q(**{json_field_valid: True}),
                    then=Cast(json_field, output_field=models.JSONField())))})

        try:
            # djangorestframework>=3.15
            orm_lookups = [
                self.construct_search(six.text_type(search_field), queryset)
                for search_field in (model_search_fields + json_search_fields)
            ]
        except TypeError:
            # djangorestframework<=3.14
            #pylint:disable=no-value-for-parameter
            orm_lookups = [
                self.construct_search(six.text_type(search_field))
                for search_field in (model_search_fields + json_search_fields)
            ]

        conditions = []
        for search_term in search_terms:
            queries = [
                self.build_search_query(orm_lookup, search_term)
                for orm_lookup in orm_lookups
            ]
            conditions.append(reduce(operator.or_, queries))
            if ('@' in search_term and 'domain' in view.search_fields and
                'email' in search_fields):
                domain = '@' + search_term.split('@')[-1]
                if not is_mail_provider_domain(domain):
                    queries = [models.Q(**{'email__iendswith': domain})]
                    conditions.append(reduce(operator.or_, queries))
        queryset = queryset.filter(reduce(operator.or_, conditions))

        if self.must_call_distinct(queryset, model_search_fields):
            # Filtering against a many-to-many field requires us to
            # call queryset.distinct() in order to avoid duplicate items
            # in the resulting queryset.
            # We try to avoid this if possible, for performance reasons.
            queryset = queryset.distinct()
        return queryset


    def build_search_query(self, orm_lookup, search_term):
        return models.Q(**{orm_lookup: search_term})


    def filter_valid_fields(self, queryset, fields, view):
        #pylint:disable=too-many-locals,protected-access
        model_fields = {
            field.name for field in queryset.model._meta.get_fields()}
        annotations = getattr(
            getattr(queryset, 'query', None), 'annotations', None)
        if annotations:
            model_fields |= set(annotations.keys())

        # We add all the fields that could be aliases then filter out the ones
        # which are not present in the model.
        valid_field_candidates = []
        alternate_fields = getattr(view, 'alternate_fields', {})
        search_fields = getattr(view, 'search_fields', [])
        json_field = self.get_json_field(view)
        for field in fields:
            lookup = None
            field_name = field
            if self.lookup_prefixes.get(field_name[0]):
                lookup = field_name[0]
                field_name = field_name[1:]
            if json_field and field_name.startswith('%s__' % json_field):
                if json_field in model_fields:
                    valid_field_candidates.append(field)
            elif field_name in search_fields:
                valid_field_candidates.append(field)
                alternate_field = alternate_fields.get(field_name, None)
                if alternate_field:
                    if lookup:
                        alternate_field = lookup + alternate_field
                    if isinstance(alternate_field, (list, tuple)):
                        valid_field_candidates += tuple(alternate_field)
                    else:
                        valid_field_candidates.append(alternate_field)

        valid_fields = []
        for field in valid_field_candidates:
            field_name = field
            lookup = self.lookup_prefixes.get(field_name[0])
            if lookup:
                field_name = field_name[1:]
            if json_field and field_name.startswith('%s__' % json_field):
                if json_field in model_fields:
                    valid_fields.append(field)
            elif '__' in field_name:
                relation, rel_field = field_name.split('__')
                try:
                    # check if the field is a relation
                    rel = queryset.model._meta.get_field(
                        relation).remote_field
                    if rel:
                        # if the field doesn't exist the
                        # call will throw an exception
                        rel.model._meta.get_field(rel_field)
                        valid_fields.append(field)
                except FieldDoesNotExist:
                    pass
            elif field_name in model_fields:
                try:
                    rel = queryset.model._meta.get_field(
                        field_name).remote_field
                except FieldDoesNotExist:
                    rel = None
                if not rel:
                    # if it is a relation fields (as a result valid),
                    # we don't want to end-up with a problem later on
                    # when we are trying `field__icontains=`.
                    valid_fields.append(field)

        LOGGER.debug("[SearchFilter.filter_valid_fields(fields=%s)] "\
            "alternate_fields=%s, search_fields=%s, json_field=%s "\
            "valid_field_candidates=%s, valid_fields=%s",
            fields, alternate_fields, search_fields, json_field,
            valid_field_candidates, valid_fields)

        return tuple(valid_fields)


    def get_json_field(self, view):
        json_field = getattr(view, 'json_field', None)
        if json_field and json_field in getattr(view, 'search_fields', []):
            return json_field
        return None


    def get_query_param(self, request, key, default_value=None):
        try:
            return request.query_params.get(key, default_value)
        except AttributeError:
            pass
        return request.GET.get(key, default_value)


    def get_query_param_list(self, request, key, default_value=None):
        try:
            return request.query_params.getlist(key, default_value)
        except AttributeError:
            pass
        return request.GET.getlist(key, default_value)


    def get_query_fields(self, request):
        return self.get_query_param_list(request, self.search_field_param)


    def get_search_terms(self, request):
        """
        Search terms are set by a ?q=... query parameter.
        When multiple search terms must be matched, they can be delimited
        by a comma.
        """
        return search_terms_as_list(
            self.get_query_param(request, self.search_param, ''))


    def get_valid_fields(self, request, queryset, view, context=None):
        #pylint:disable=protected-access,unused-argument
        if context is None:
            context = {}

        fields = self.get_query_fields(request)
        # client-supplied fields take precedence
        if fields:
            fields = self.filter_valid_fields(queryset, fields, view)
        # if there are no fields (due to empty query params or wrong
        # fields we fallback to fields specified in the view
        if not fields:
            fields = getattr(view, 'search_fields', [])
            fields = self.filter_valid_fields(queryset, fields, view)
        return fields


    def get_schema_operation_parameters(self, view):
        search_fields = getattr(view, 'search_fields', None)
        json_field = self.get_json_field(view)
        search_field_names = []
        if search_fields:
            for search_field in search_fields:
                if isinstance(search_field, tuple):
                    search_field_names += [search_field[1]]
                else:
                    search_field_names += [search_field]
        search_fields_description = (
            "restrict searches to one or more fields in: %(search_fields)s."\
            " searches all fields when unspecified.")
        if json_field:
            search_fields_description += (
            " If %(json_field)s is valid JSON, using target keys works"\
            " by adding a '__' between %(json_field)s and the target key"\
            " (example: '%(json_field)s__birth_date').")
        search_fields_description = search_fields_description % {
            'json_field': json_field,
            'search_fields': ', '.join(search_field_names)}
        return [
            {
                'name': self.search_param,
                'required': False,
                'in': 'query',
                'description': force_str(
                    "value to search for in the fields specified by %s" %
                    self.search_field_param),
                'schema': {
                    'type': 'string',
                },
            },
            {
                'name': self.search_field_param,
                'required': False,
                'in': 'query',
                'description': force_str(search_fields_description),
                'schema': {
                    'type': 'string',
                },
            },
        ]


class OrderingFilter(BaseOrderingFilter):

    def filter_queryset(self, request, queryset, view):
        #pylint:disable=too-many-locals
        ordering = self.get_ordering(request, queryset, view)

        json_field = self.get_json_field(view)
        json_field_as_json = '%s_json' % (json_field if json_field else "")
        model_fields = []
        json_fields = []
        ordering_fields = []
        for field in ordering:
            field_name = field
            lookup = None
            if field_name.startswith('-'):
                lookup = '-'
                field_name = field_name[1:]
            if json_field and field_name.startswith('%s__' % json_field):
                json_field_name = field_name.replace(
                    json_field, json_field_as_json)
                json_fields += [
                    (lookup + json_field_name) if lookup else json_field_name]
                ordering_fields += [
                    (lookup + json_field_name) if lookup else json_field_name]
            else:
                model_fields += [field]
                ordering_fields += [field]
        if json_fields:
            json_field_valid = "%s_valid" % json_field_as_json
            if settings.IS_JSON_SQL_FEATURE_AVAILABLE:
                queryset = queryset.annotate(
                    **{json_field_valid: RawSQL("%s IS JSON" % json_field, [])})
            else:
                # sqlite3 defines a `JSON_VALID` function.
                # PostgresQL < 16 requires to create a database function.
                queryset = queryset.annotate(**{json_field_valid: models.Func(
                    json_field, function='JSON_VALID',
                    output_field=models.BooleanField())})
            queryset = queryset.annotate(
                    **{json_field_as_json: models.Case(
                    models.When(models.Q(**{json_field_valid: True}),
                    then=Cast(json_field, output_field=models.JSONField())))})

        if ordering_fields:
            return queryset.order_by(*ordering_fields)

        return queryset


    def get_json_field(self, view):
        json_field = getattr(view, 'json_field', None)
        if json_field in [field[0]
                          for field in getattr(view, 'ordering_fields', [])]:
            return json_field
        return None


    def get_query_param(self, request, key, default_value=None):
        try:
            return request.query_params.getlist(key, default_value)
        except AttributeError:
            pass
        return request.GET.get(key, default_value)


    def get_valid_fields(self, queryset, view, context=None):
        #pylint:disable=protected-access

        if context is None:
            context = {}

        model_fields = {
            field.name for field in queryset.model._meta.get_fields()}
        # XXX base
        base_fields = super(OrderingFilter, self).get_valid_fields(
            queryset, view, context=context)
        alternate_fields = getattr(view, 'alternate_fields', {})
        for field in base_fields:
            alternate_field = alternate_fields.get(field[0], None)
            if alternate_field:
                if isinstance(alternate_field, (list, tuple)):
                    base_fields += [(item, item) for item in alternate_field]
                else:
                    base_fields += [(alternate_field, alternate_field)]

        json_field = self.get_json_field(view)
        valid_fields = []
        for field in base_fields:
            field_name = field[0]
            if json_field and field_name.startswith('%s__' % json_field):
                if json_field in model_fields:
                    valid_fields.append(field)
            elif '__' in field_name:
                relation, rel_field = field_name.split('__')
                try:
                    # check if the field is a relation
                    rel = queryset.model._meta.get_field(relation).remote_field
                    if rel:
                        # if the field doesn't exist the
                        # call will throw an exception
                        rel.model._meta.get_field(rel_field)
                        valid_fields.append(field)
                except FieldDoesNotExist:
                    pass
            elif field_name in model_fields:
                valid_fields.append(field)
        return tuple(valid_fields)


    def remove_invalid_fields(self, queryset, fields, view, request):
        json_field = self.get_json_field(view)
        valid_fields = {item[1]: item[0]
            for item in self.get_valid_fields(
                queryset, view, {'request': request})}
        ordering = []
        for term in fields:
            alias = term
            reverse = False
            if alias.startswith('-'):
                alias = alias[1:]
                reverse = True
            if json_field and alias.startswith('%s__' % json_field):
                real_field = alias
            else:
                real_field = valid_fields.get(alias)
            if real_field:
                if reverse:
                    real_field = '-' + real_field
                ordering.append(real_field)

        return ordering


    def get_ordering(self, request, queryset, view):
        # We use an alternate ordering if the fields are not present
        # in the second model.
        # (ex: Organization.full_name vs. User.first_name)
        ordering = []
        default = self.get_default_ordering(view)
        if default:
            ordering = self.remove_invalid_fields(
                queryset, default, view, request)
        default_ordering = list(ordering)
        params = self.get_query_param(request, self.ordering_param)
        if params:
            if isinstance(params, six.string_types):
                params = params.split(',')
            fields = [param.strip() for param in params]
            alternate_fields = getattr(view, 'alternate_fields', {})
            for field in fields:
                reverse = False
                if field.startswith('-'):
                    field = field[1:]
                    reverse = True
                alternate_field = alternate_fields.get(field, None)
                if alternate_field:
                    if reverse:
                        if isinstance(alternate_field, (list, tuple)):
                            fields += ['-%s' % item for item in alternate_field]
                        else:
                            fields += ['-%s' % alternate_field]
                    else:
                        if isinstance(alternate_field, (list, tuple)):
                            fields += alternate_field
                        else:
                            fields += [alternate_field]
            ordering = self.remove_invalid_fields(
                queryset, fields, view, request) + default_ordering
        LOGGER.debug("[OrderingFilter] params=%s, default_ordering=%s,"\
            " ordering_fields=%s", params, default_ordering, ordering)
        return ordering

    def get_schema_operation_parameters(self, view):
        json_field = self.get_json_field(view)
        ordering_fields = getattr(view, 'ordering_fields', [])
        sort_fields_description = "sort by %(ordering_fields)s. If a field "\
            " is preceded by a minus sign ('-'), the order will be reversed."\
            " Multiple 'o' parameters can be specified to produce a stable"\
            " sort."
        if json_field:
            sort_fields_description += " If %(json_field)s is valid JSON,"\
                " using target keys works by adding a '__' between"\
                " %(json_field)s and the target key"\
                " (example: '%(json_field)s__birth_date')."
        sort_fields_description = sort_fields_description % {
            'json_field': json_field,
            'ordering_fields': ', '.join([
                field[1] for field in ordering_fields])
        }
        return [
            {
                'name': self.ordering_param,
                'required': False,
                'in': 'query',
                'description': force_str(sort_fields_description),
                'schema': {
                    'type': 'string',
                },
            },
        ]


class DateRangeFilter(BaseFilterBackend):

    forced_date_range = True
    date_field = 'created_at'
    alternate_date_field = 'date_joined'
    ends_at_param = 'ends_at'
    start_at_param = 'start_at'
    timezone_param = None # 'timezone'

    def get_params(self, request, view):
        tz_ob = None
        if self.timezone_param:
            tz_str = request.query_params.get(self.timezone_param)
            if tz_str:
                tz_ob = timezone_or_utc(tz_str)
        if not tz_ob:
            organization = getattr(view, 'organization', None)
            if organization:
                tz_ob = timezone_or_utc(organization.default_timezone)
        ends_at = None
        if self.ends_at_param:
            ends_at = request.query_params.get(self.ends_at_param)
        start_at = request.query_params.get(self.start_at_param)
        forced_date_range = getattr(view, 'forced_date_range',
            self.forced_date_range)
        if forced_date_range or ends_at:
            if ends_at is not None:
                ends_at = ends_at.strip('"')
            ends_at = datetime_or_now(ends_at, tzinfo=tz_ob)
        if start_at:
            start_at = datetime_or_now(start_at.strip('"'), tzinfo=tz_ob)
        return start_at, ends_at

    def get_date_field(self, model):
        #pylint:disable=protected-access
        model_fields = {
            field.name for field in model._meta.get_fields()}
        if self.date_field in model_fields:
            return self.date_field
        if self.alternate_date_field in model_fields:
            return self.alternate_date_field
        return None

    def filter_queryset(self, request, queryset, view):
        start_at, ends_at = self.get_params(request, view)
        field = self.get_date_field(queryset.model)
        if not field:
            return queryset
        kwargs = {}
        if ends_at:
            kwargs.update({'%s__lt' % field: ends_at})
        if start_at:
            kwargs.update({'%s__gte' % field: start_at})
        return queryset.filter(**kwargs)

    def get_schema_operation_parameters(self, view):
        fields = super(DateRangeFilter, self).get_schema_operation_parameters(
            view)
        if self.start_at_param:
            fields += [{
                'name': self.start_at_param,
                'required': False,
                'in': 'query',
                'description': force_str("date/time in ISO 8601 format"),
                'schema': {
                    'type': 'string',
                },
            }]
        if self.ends_at_param:
            fields += [{
                'name': self.ends_at_param,
                'required': False,
                'in': 'query',
                'description': force_str("date/time in ISO 8601 format"),
                'schema': {
                    'type': 'string',
                },
            }]
        if self.timezone_param:
            fields += [{
                'name': self.timezone_param,
                'required': False,
                'in': 'query',
                'description': force_str("timezone"),
                'schema': {
                    'type': 'string',
                },
            }]
        return fields


class IntersectPeriodFilter(DateRangeFilter):
    """
    Returns any subscription, active or churned, that intersects
    the period specified by [start_at,ends_at[
    """
    forced_date_range = False

    def get_period_fields(self, model):
        #pylint:disable=unused-argument
        return ('created_at', 'ends_at')

    def filter_queryset(self, request, queryset, view):
        start_at, ends_at = self.get_params(request, view)
        start_field, ends_field = self.get_period_fields(queryset.model)
        if not (start_field and ends_field):
            return queryset
        # We assume the following condition always holds true:
        #   ``model.start_field < model.ends_field``
        kwargs = {}
        if ends_at:
            kwargs.update({'%s__lt' % start_field: ends_at})
        if start_at:
            kwargs.update({'%s__gte' % ends_field: start_at})
        return queryset.filter(**kwargs)


class ActiveInPeriodFilter(IntersectPeriodFilter):
    """
    Returns subscriptions that are currently active,
    extends beyond `ends_at` and were started after
    `start_at` when specified.
    """
    forced_date_range = True
    ends_at_param = None

    def filter_queryset(self, request, queryset, view):
        start_at, ends_at = self.get_params(request, view)
        start_field, ends_field = self.get_period_fields(queryset.model)
        if not (start_field and ends_field):
            return queryset
        # We assume the following condition always holds true:
        #   ``model.start_field < model.ends_field``
        kwargs = {}
        if ends_at:
            kwargs.update({
                '%s__lt' % start_field: ends_at,
                '%s__gte' % ends_field: ends_at
            })
        if start_at:
            kwargs.update({'%s__gte' % start_field: start_at})
        return queryset.filter(**kwargs)


class ChurnedInPeriodFilter(IntersectPeriodFilter):
    """
    Returns any churned subscription that intersects
    the period specified by [start_at,ends_at[

    ``subscription.ends_at >= start_at && subscription.ends_at < end_at``
    """
    forced_date_range = True

    def filter_queryset(self, request, queryset, view):
        start_at, ends_at = self.get_params(request, view)
        start_field, ends_field = self.get_period_fields(queryset.model)
        if not (start_field and ends_field):
            return queryset
        # We assume the following condition always holds true:
        #   ``model.start_field < model.ends_field``
        kwargs = {}
        if start_at:
            kwargs.update({'%s__gte' % ends_field: start_at})
        if ends_at:
            kwargs.update({'%s__lt' % ends_field: ends_at})
        return queryset.filter(**kwargs)
