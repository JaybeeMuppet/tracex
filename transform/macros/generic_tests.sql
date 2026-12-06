{# Data quality tests used in the schema.yml files. Each returns the failing rows. #}

{% test valid_eth_address(model, column_name) %}
select {{ column_name }} from {{ model }}
where {{ column_name }} is not null and {{ column_name }} !~ '^0x[0-9a-f]{40}$'
{% endtest %}

{% test valid_tx_hash(model, column_name) %}
select {{ column_name }} from {{ model }}
where {{ column_name }} !~ '^0x[0-9a-f]{64}$'
{% endtest %}

{% test positive(model, column_name) %}
select {{ column_name }} from {{ model }}
where {{ column_name }} <= 0
{% endtest %}

{% test non_negative(model, column_name) %}
select {{ column_name }} from {{ model }}
where {{ column_name }} < 0
{% endtest %}
