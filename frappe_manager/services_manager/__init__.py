from enum import Enum


class ServicesEnum(str, Enum):
    mariadb = "mariadb"
    postgres = "postgres"
    nginx_proxy = "nginx-proxy"
    all = "all"
