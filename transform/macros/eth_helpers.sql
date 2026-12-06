{# Reusable SQL snippets for the staging models. #}

{% macro unix_to_ts(expr) -%}
    to_timestamp(({{ expr }})::bigint)
{%- endmacro %}

{% macro lower_addr(expr) -%}
    nullif(lower(trim({{ expr }})), '')
{%- endmacro %}

{# Raw integer amount (as text) divided by 10^decimals, exact numeric maths. #}
{% macro scale_amount(raw, decimals) -%}
    ({{ raw }})::numeric / power(10::numeric, coalesce({{ decimals }}, 0))
{%- endmacro %}
