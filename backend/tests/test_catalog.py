from app.research_runner import matching_catalog_links

def test_catalog_only_follows_exact_name_on_same_host():
    data={'url':'https://example.org/library/','links':[('Библиотека №12','https://example.org/12'),('Библиотека №12','https://other.example/12'),('Библиотека №13','https://example.org/13')]}
    assert matching_catalog_links(data,'Библиотека №12')==['https://example.org/12']
