from app.search import build_queries, classify_instrument
def test_query_contains_place_and_category(): assert 'Королёв' in build_queries(['Королёв'],['Библиотеки'],[])[0]
def test_acoustic_piano_is_classified(): assert classify_instrument('В зале установлено пианино')[0] == 'акустическое пианино'
