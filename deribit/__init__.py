from deribit.option_chain import fetch_deribit_option_chain, fetch_index_price
from deribit.rest import DeribitRest

__all__ = [
    "DeribitRest",
    "OptionsRebalancer",
    "fetch_deribit_option_chain",
    "fetch_index_price",
]


def __getattr__(name: str):
    if name == "OptionsRebalancer":
        from deribit.executor import OptionsRebalancer
        return OptionsRebalancer
    raise AttributeError(name)
